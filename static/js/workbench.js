(function () {
/* foreman workbench (Option B): App-centric master-detail workspace.
   Replaces the 7 flat pipeline tabs with:
   - Attention (all apps: waiting on you, unlanded branches, open proposals,
     unsynced Field Notes, active runs strip, Feature Factory bar)
   - Apps (one rail row per registered app with live status dot & badge,
     opening a focused 4-tab App Workspace: Overview, Work, Screenshots,
     Landings & Notes)
   - Autopilot & Models (system controls, safety meters, models, patterns,
     digests). */
"use strict";

const WB = {
  mode: "attention",   // "attention" | "app" | "system" | "usage"
  app: "All",
  sub: "overview",     // "overview" | "work" | "screenshots" | "landings"
  repos: [],
  stats: {},           // repo -> { dot, badge, summary, running, needs, proposals, notes, plans, unlanded }
  activeBatches: [],
  overview: null,
  lastStatsAt: 0,
  railSig: "",
  activeSig: "",
};

async function wbFetch(url) {
  try { return await fetchJSON(url); } catch (e) { return null; }
}

function visiblePages() {
  if (WB.mode === "attention") return ["landing", "proposals"];
  if (WB.mode === "system") return ["budget"];
  if (WB.mode === "usage") return ["usage"];
  if (WB.sub === "overview") return ["landing", "proposals", "runs"];
  if (WB.sub === "work") return ["runs", "queue", "plans"];
  if (WB.sub === "screenshots") return ["review"];
  if (WB.sub === "landings") return ["landing"];
  return ["landing", "proposals"];
}

function activeKeyPage() {
  if (WB.mode === "attention") return "proposals";
  if (WB.mode === "system") return "budget";
  if (WB.mode === "usage") return "usage";
  if (WB.sub === "screenshots") return "review";
  if (WB.sub === "work") return "runs";
  if (WB.sub === "landings") return "landing";
  return "proposals";
}

function applyHash() {
  const h = (window.location.hash || "").replace(/^#/, "");
  if (!h || h === "attention") {
    WB.mode = "attention";
    WB.app = "All";
    return;
  }
  if (h === "system" || h === "budget") {
    WB.mode = "system";
    WB.app = "All";
    return;
  }
  if (h === "usage") {
    WB.mode = "usage";
    WB.app = "All";
    return;
  }
  const m = /^app\/([^/]+)(?:\/([^/]+))?$/.exec(h);
  if (m) {
    WB.mode = "app";
    WB.app = decodeURIComponent(m[1]);
    const sub = m[2] || "overview";
    WB.sub = ["overview", "work", "screenshots", "landings"].indexOf(sub) >= 0
      ? sub : "overview";
  }
}

function writeHash() {
  const next = WB.mode === "attention" ? "#attention"
    : WB.mode === "system" ? "#system"
    : WB.mode === "usage" ? "#usage"
    : "#app/" + encodeURIComponent(WB.app) + "/" + WB.sub;
  if (window.location.hash !== next) {
    try { history.replaceState(null, "", next); } catch (e) { /* ignore */ }
  }
}

function paintShell() {
  const root = $("app");
  if (root) {
    root.dataset.wb = WB.mode;
    root.dataset.sub = WB.sub;
  }
  const attnHead = $("wb-attention-head");
  const appHead = $("wb-app-head");
  const factoryBar = $("factory-bar");
  const activeStrip = $("attention-active");

  if (attnHead) attnHead.hidden = WB.mode !== "attention";
  if (appHead) appHead.hidden = WB.mode !== "app";
  if (factoryBar) {
    factoryBar.hidden = !(WB.mode === "attention"
      || (WB.mode === "app" && WB.sub === "overview"));
  }
  if (activeStrip) {
    activeStrip.hidden = !(WB.mode === "attention" && WB.activeBatches.length > 0);
  }

  const vis = visiblePages();
  document.querySelectorAll(".page").forEach((p) => {
    const name = p.id.replace(/^page-/, "");
    p.hidden = vis.indexOf(name) < 0;
  });

  // Rail active highlights
  const navAttn = $("wb-nav-attention");
  if (navAttn) {
    if (WB.mode === "attention") navAttn.setAttribute("aria-current", "page");
    else navAttn.removeAttribute("aria-current");
  }
  const navSys = $("wb-nav-system");
  if (navSys) {
    if (WB.mode === "system") navSys.setAttribute("aria-current", "page");
    else navSys.removeAttribute("aria-current");
  }
  const navUsage = $("wb-nav-usage");
  if (navUsage) {
    if (WB.mode === "usage") navUsage.setAttribute("aria-current", "page");
    else navUsage.removeAttribute("aria-current");
  }
  document.querySelectorAll("#rail-apps .rail-item").forEach((b) => {
    if (WB.mode === "app" && b.dataset.wbApp === WB.app)
      b.setAttribute("aria-current", "page");
    else b.removeAttribute("aria-current");
  });

  // App subnav highlights
  document.querySelectorAll("#app-subnav .subtab").forEach((b) => {
    if (b.dataset.sub === WB.sub) b.setAttribute("aria-current", "page");
    else b.removeAttribute("aria-current");
  });

  if (WB.mode === "app") paintAppHeader();
}

function paintAppHeader() {
  const title = $("app-title");
  if (title) title.textContent = WB.app;
  const st = WB.stats[WB.app] || {};
  const sum = $("app-summary");
  if (sum) sum.textContent = st.summary || "Registered app";

  const cWork = $("sub-count-work");
  if (cWork) {
    const n = (st.running || 0) + (st.queue || 0) + (st.plans || 0);
    cWork.textContent = n ? String(n) : "";
  }
  const cLand = $("sub-count-landings");
  if (cLand) {
    const n = (st.unlanded || 0) + (st.notes || 0);
    cLand.textContent = n ? String(n) : "";
  }

  // Sync App Header action button states from underlying controls
  const srcCrit = $("critique-start");
  const dstCrit = $("app-act-critique");
  if (srcCrit && dstCrit) {
    dstCrit.disabled = srcCrit.disabled;
    dstCrit.title = srcCrit.title || "";
    dstCrit.textContent = srcCrit.textContent || "Start critique…";
  }
  const srcDisp = $("queue-dispatch");
  const dstDisp = $("app-act-dispatch");
  if (srcDisp && dstDisp) {
    dstDisp.disabled = srcDisp.disabled;
    dstDisp.title = srcDisp.title || "";
    dstDisp.textContent = srcDisp.textContent || "Dispatch pending";
  }
  const srcProbe = $("review-probe");
  const dstProbe = $("app-act-probe");
  if (srcProbe && dstProbe) {
    dstProbe.disabled = srcProbe.disabled;
    dstProbe.title = srcProbe.title || "";
  }
}

function closeMobileRail() {
  const root = $("app");
  const toggle = $("rail-toggle");
  if (root) root.classList.remove("rail-open");
  if (toggle) toggle.setAttribute("aria-expanded", "false");
}

async function activateVisible(forceRefresh) {
  state.app = WB.mode === "app" ? WB.app : "All";
  state.page = activeKeyPage();
  const vis = visiblePages();
  const calls = [];
  vis.forEach((name) => {
    const pg = PAGES[name];
    if (!pg) return;
    const fn = forceRefresh ? pg.onShow : (pg.onTick || pg.onShow);
    if (fn) calls.push(Promise.resolve().then(() => fn()));
  });
  // Keep Factory bar populated on Attention & App Overview
  if ((WB.mode === "attention" || (WB.mode === "app" && WB.sub === "overview"))
      && forceRefresh && PAGES.plans && PAGES.plans.onShow) {
    calls.push(Promise.resolve().then(() => PAGES.plans.onShow()));
  }
  // Keep Patterns loaded on System view & Autopilot telemetry refreshed globally
  if (WB.mode === "system" && forceRefresh && PAGES.proposals && PAGES.proposals.onShow) {
    calls.push(Promise.resolve().then(() => PAGES.proposals.onShow()));
  }
  if (WB.mode !== "system" && PAGES.budget && PAGES.budget.onTick) {
    calls.push(Promise.resolve().then(() => PAGES.budget.onTick()));
  }
  await Promise.all(calls);
  if (WB.mode === "app") paintAppHeader();
}

function goAttention() {
  WB.mode = "attention";
  WB.app = "All";
  closeMobileRail();
  writeHash();
  paintShell();
  activateVisible(true);
}

function goApp(app, sub) {
  if (!app || app === "All") { goAttention(); return; }
  WB.mode = "app";
  WB.app = app;
  WB.sub = sub || "overview";
  closeMobileRail();
  writeHash();
  paintShell();
  activateVisible(true);
}

function goSystem() {
  WB.mode = "system";
  WB.app = "All";
  closeMobileRail();
  writeHash();
  paintShell();
  activateVisible(true);
}

function goUsage() {
  WB.mode = "usage";
  WB.app = "All";
  closeMobileRail();
  writeHash();
  paintShell();
  activateVisible(true);
}

function renderAppRail() {
  const box = $("rail-apps");
  const count = $("rail-apps-count");
  if (!box) return;
  if (count) count.textContent = WB.repos.length ? String(WB.repos.length) : "";
  const sig = JSON.stringify([WB.mode, WB.app, WB.repos.map((r) => {
    const s = WB.stats[r] || {};
    return [r, s.dot || "idle", s.badge || 0, s.needs || 0];
  })]);
  if (sig === WB.railSig) return;
  WB.railSig = sig;
  box.innerHTML = WB.repos.map((repo) => {
    const st = WB.stats[repo] || {};
    const cur = WB.mode === "app" && WB.app === repo ? ' aria-current="page"' : "";
    const badge = st.badge
      ? '<span class="nav-count' + (st.needs ? " warn" : "") + '">' + esc(st.badge) + "</span>"
      : "";
    return '<button class="rail-item" type="button" data-wb-app="' + esc(repo) + '"' + cur
      + ' title="' + esc(st.summary || repo) + '">'
      + '<span class="rail-item-label">'
      + '<span class="dot ' + esc(st.dot || "idle") + '" aria-hidden="true"></span>'
      + '<span>' + esc(repo) + "</span>"
      + "</span>" + badge + "</button>";
  }).join("");
}

function renderActiveStrip() {
  const strip = $("attention-active");
  const list = $("attention-active-list");
  const meta = $("attention-active-meta");
  if (!strip || !list) return;
  const sig = JSON.stringify(WB.activeBatches);
  if (sig !== WB.activeSig) {
    WB.activeSig = sig;
    if (meta) meta.textContent = WB.activeBatches.length + " active";
    list.innerHTML = WB.activeBatches.map((b) =>
      '<button class="wb-active-row" type="button" data-jump-work="' + esc(b.repo) + '"'
      + ' data-jump-sub="' + esc(b.sub || "work") + '">'
      + '<span><b>' + esc(b.repo) + "</b> · " + esc(b.label) + "</span>"
      + '<span class="chip ' + esc(b.cls) + '">' + esc(b.status) + "</span>"
      + "</button>"
    ).join("");
  }
  strip.hidden = !(WB.mode === "attention" && WB.activeBatches.length > 0);
}

async function refreshAppStats(force) {
  const now = Date.now();
  if (!force && now - WB.lastStatsAt < 4000) return;
  WB.lastStatsAt = now;
  const [probesData, pendingData, propData, fnData, batchData, queueData] =
    await Promise.all([
      wbFetch("/api/probes"),
      wbFetch("/api/pending"),
      wbFetch("/api/proposals"),
      wbFetch("/api/field-notes"),
      wbFetch("/api/batches"),
      wbFetch("/api/queue"),
    ]);

  const repos = (probesData && Array.isArray(probesData.repos)) ? probesData.repos.slice()
    : (propData && Array.isArray(propData.repos)) ? propData.repos.slice()
    : WB.repos;
  if (repos.length) WB.repos = repos;

  const stats = {};
  WB.repos.forEach((r) => {
    stats[r] = { dot: "idle", badge: 0, needs: 0, running: 0, proposals: 0,
                 notes: 0, unlanded: 0, queue: 0, plans: 0, summary: "Idle" };
  });
  const ensure = (r) => {
    if (!r) return null;
    if (!stats[r]) {
      stats[r] = { dot: "idle", badge: 0, needs: 0, running: 0, proposals: 0,
                   notes: 0, unlanded: 0, queue: 0, plans: 0, summary: "Idle" };
      if (WB.repos.indexOf(r) < 0) WB.repos.push(r);
    }
    return stats[r];
  };

  // Needs you
  const needs = (WB.overview && Array.isArray(WB.overview.needs_you))
    ? WB.overview.needs_you : [];
  needs.forEach((n) => {
    const s = ensure(n.app);
    if (s) s.needs += 1;
  });

  // Pending / unlanded / landing / repair
  ((pendingData && pendingData.repos) || []).forEach((r) => {
    const s = ensure(r.repo);
    if (!s) return;
    const commits = (r.commits || []).length;
    if (commits) s.unlanded += commits;
    const ls = r.landing && r.landing.status;
    if (ls === "running") s.running += 1;
    // A terminal failed landing only needs the operator while it still has
    // unlanded commits on the work branch; otherwise the global Needs You
    // card and the landing page correctly show nothing to do.
    if (commits && (ls === "held" || ls === "exhausted" || ls === "infra_failed")) s.needs += 1;
    if (r.repair && (r.repair.status === "running" || r.repair.status === "parked"))
      s.running += 1;
  });

  // Open proposals + live critiques
  ((propData && propData.proposals) || []).forEach((p) => {
    if (p.status !== "open") return;
    const s = ensure(p.repo);
    if (s) s.proposals += 1;
  });
  const crits = (propData && propData.critiques) || {};
  Object.keys(crits).forEach((repo) => {
    const c = crits[repo];
    if (c && (c.status === "running" || c.status === "parked")) {
      const s = ensure(repo);
      if (s) s.running += 1;
    }
  });

  // Unsynced field notes
  ((fnData && fnData.unsynced) || []).forEach((n) => {
    const s = ensure(n.repo);
    if (s) s.notes += 1;
  });

  // Active batches & probes
  const activeBatches = [];
  ((probesData && probesData.probes) || []).forEach((p) => {
    if (p.status !== "running" && p.status !== "parked") return;
    const s = ensure(p.app);
    if (s) s.running += 1;
    activeBatches.push({
      repo: p.app,
      label: "probe",
      status: p.status === "parked" ? "needs you" : "probing",
      cls: p.status === "parked" ? "warn" : "run",
      sub: "screenshots",
    });
  });
  (Array.isArray(batchData) ? batchData : []).forEach((b) => {
    const entries = b.entries || [];
    const live = entries.some((e) =>
      ["queued", "starting", "running", "parked", "proving"].indexOf(e.status) >= 0);
    if (!live) return;
    const s = ensure(b.repo);
    if (s) s.running += 1;
    const parked = b.needs_answer || entries.some((e) => e.status === "parked");
    const first = entries[0] || {};
    activeBatches.push({
      repo: b.repo,
      label: first.task_id || b.id,
      status: parked ? "needs you" : (entries.some((e) => e.status === "running" || e.status === "proving") ? "running" : "queued"),
      cls: parked ? "warn" : "run",
    });
  });
  WB.activeBatches = activeBatches;

  // Pending queue tasks
  (Array.isArray(queueData) ? queueData : []).forEach((t) => {
    if (t.status !== "pending") return;
    const s = ensure(t.repo);
    if (s) s.queue += 1;
  });

  // Plans open from cached state.plans if present
  const planMap = (state.plans && state.plans.items) || {};
  Object.keys(planMap).forEach((repo) => {
    const openCount = (planMap[repo] || []).filter((it) => !it.done).length;
    if (!openCount) return;
    const s = stats[repo];
    if (s) s.plans = openCount;
  });

  // Compute dot, badge, and 1-line summary
  WB.repos.forEach((r) => {
    const s = stats[r];
    s.badge = s.needs + s.proposals + s.notes + s.running;
    if (s.needs > 0) s.dot = "warn";
    else if (s.running > 0) s.dot = "run";
    else if (s.notes > 0 || s.proposals > 0 || s.unlanded > 0) s.dot = "ok";
    else s.dot = "idle";

    const parts = [];
    if (s.needs) parts.push(s.needs + " waiting on you");
    if (s.running) parts.push(s.running + " active");
    if (s.notes) parts.push(s.notes + " Field Note" + (s.notes === 1 ? "" : "s"));
    if (s.proposals) parts.push(s.proposals + " proposal" + (s.proposals === 1 ? "" : "s"));
    if (s.queue) parts.push(s.queue + " queued");
    if (s.unlanded) parts.push(s.unlanded + " unlanded");
    if (s.plans) parts.push(s.plans + " plan item" + (s.plans === 1 ? "" : "s"));
    s.summary = parts.length ? parts.join(" · ") : "Clean and idle";
  });

  WB.stats = stats;
  renderAppRail();
  renderActiveStrip();
  if (WB.mode === "app") paintAppHeader();
}

function wireWorkbench() {
  const navAttn = $("wb-nav-attention");
  if (navAttn) navAttn.addEventListener("click", goAttention);

  const navSys = $("wb-nav-system");
  if (navSys) navSys.addEventListener("click", goSystem);

  const navUsage = $("wb-nav-usage");
  if (navUsage) navUsage.addEventListener("click", goUsage);

  const brand = $("brand-home");
  if (brand) brand.addEventListener("click", goAttention);

  const stripBtn = $("rail-strip-btn");
  if (stripBtn) stripBtn.addEventListener("click", goAttention);

  const topAp = $("top-ap-summary");
  if (topAp) topAp.addEventListener("click", goSystem);

  const railToggle = $("rail-toggle");
  if (railToggle) {
    railToggle.addEventListener("click", () => {
      const root = $("app");
      if (!root) return;
      const open = root.classList.toggle("rail-open");
      railToggle.setAttribute("aria-expanded", open ? "true" : "false");
    });
  }

  const railApps = $("rail-apps");
  if (railApps) {
    railApps.addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-wb-app]");
      if (btn) goApp(btn.dataset.wbApp, "overview");
    });
  }

  const subnav = $("app-subnav");
  if (subnav) {
    subnav.addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-sub]");
      if (btn && WB.mode === "app") goApp(WB.app, btn.dataset.sub);
    });
  }

  const activeList = $("attention-active-list");
  if (activeList) {
    activeList.addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-jump-work]");
      if (btn) goApp(btn.dataset.jumpWork, btn.dataset.jumpSub || "work");
    });
  }

  // Proxy convenience action buttons in Attention / App / System headers
  const proxy = (srcId, targetId) => {
    const src = $(srcId);
    if (!src) return;
    src.addEventListener("click", () => {
      const dst = $(targetId);
      if (dst && !dst.disabled) dst.click();
    });
  };
  proxy("attn-sync-proposals", "proposal-sync");
  proxy("attn-probe-all", "review-probe-all");
  proxy("app-act-probe", "review-probe");
  proxy("app-act-critique", "critique-start");
  proxy("app-act-dispatch", "queue-dispatch");
  proxy("sys-dispatch-all", "queue-dispatch-all");
  proxy("sys-probe-all", "review-probe-all");

  window.addEventListener("hashchange", () => {
    applyHash();
    paintShell();
    activateVisible(true);
  });
}

window.WORKBENCH = {
  boot: () => {
    wireWorkbench();
    applyHash();
    paintShell();
    activateVisible(true);
    refreshAppStats(true);
  },
  onOverview: (d) => {
    WB.overview = d;
  },
  onTick: async () => {
    await activateVisible(false);
    await refreshAppStats(false);
  },
  onAppChange: (app) => {
    if (!app || app === "All") goAttention();
    else goApp(app, WB.mode === "app" ? WB.sub : "overview");
  },
  activeKeyPage: activeKeyPage,
  goAttention: goAttention,
  goApp: goApp,
  goSystem: goSystem,
  goUsage: goUsage,
};
})();
