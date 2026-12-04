/* foreman usage: the token and cost telemetry page.
   Reads /api/usage and paints totals, a stage/model/repo/tier/source
   breakdown, and the most expensive sessions. Observational only: no
   controls here change orchestration or billing. */
(function () {
"use strict";

const USAGE = { days: 30, by: "role", data: null, loading: false };

const KEY_LABELS = {
  role: "Stage",
  model: "Model",
  repo: "Repo",
  tier: "Tier",
  source: "Source",
};

function fmtTokens(n) {
  n = Number(n || 0);
  if (n >= 1e9) return (n / 1e9).toFixed(2) + "B";
  if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1) + "k";
  return String(Math.round(n));
}

function fmtMoney(n) {
  const v = Number(n || 0);
  if (!v) return "$0.00";
  if (v < 0.01) return "$" + v.toFixed(4);
  if (v < 1) return "$" + v.toFixed(3);
  return "$" + v.toFixed(2);
}

function fmtPercent(v) {
  return Math.round(Number(v || 0) * 100) + "%";
}

function fmtDuration(ms) {
  const s = Math.max(0, Math.round(Number(ms || 0) / 1000));
  if (s < 60) return s + "s";
  if (s < 3600) return Math.floor(s / 60) + "m " + (s % 60) + "s";
  return Math.floor(s / 3600) + "h " + Math.floor((s % 3600) / 60) + "m";
}

function paintStats(t) {
  const box = $("usage-page-stats");
  if (!box) return;
  const sessions = Number(t.sessions || 0);
  const cost = Number(t.cost_usd || 0);
  const cards = [
    ["Sessions", String(sessions)],
    ["Total cost", fmtMoney(cost)],
    ["Avg / session", fmtMoney(sessions ? cost / sessions : 0)],
    ["Input tokens", fmtTokens(t.input)],
    ["Cached input", fmtPercent(t.cache_share)],
    ["Output tokens", fmtTokens(t.output)],
    ["Reasoning tokens", fmtTokens(t.reasoning)],
    ["Wall time", fmtDuration(t.duration_ms)],
  ];
  box.innerHTML = cards.map(function (c) {
    return '<div class="card meter-card">'
      + '<div class="meter-label">' + esc(c[0]) + '</div>'
      + '<div class="meter-val">' + esc(c[1]) + '</div>'
      + '</div>';
  }).join("");
}

function paintRows() {
  const body = $("usage-page-rows");
  const head = $("usage-page-keyhead");
  if (head) head.textContent = KEY_LABELS[USAGE.by] || "Key";
  if (!body) return;
  const d = USAGE.data || {};
  const rows = d["by_" + USAGE.by] || [];
  const totalCost = Number((d.totals && d.totals.cost_usd) || 0);
  if (!rows.length) {
    body.innerHTML = '<tr><td colspan="7" class="muted">No usage recorded in this window.</td></tr>';
    return;
  }
  body.innerHTML = rows.map(function (g) {
    const cost = Number(g.cost_usd || 0);
    const share = totalCost > 0 ? Math.min(100, (cost / totalCost) * 100) : 0;
    return "<tr>"
      + '<td class="mono">' + esc(g.key || "(unknown)") + "</td>"
      + '<td class="num">' + esc(g.sessions || 0) + "</td>"
      + '<td class="num">' + esc(fmtMoney(cost)) + "</td>"
      + '<td><span class="usage-share" title="' + esc(share.toFixed(1)) + '% of cost">'
      + '<i style="width:' + esc(share.toFixed(1)) + '%"></i></span></td>'
      + '<td class="num">' + esc(fmtTokens(g.input))
      + ' <span class="sub">' + esc(fmtPercent(g.cache_share)) + "</span></td>"
      + '<td class="num">' + esc(fmtTokens(g.output)) + "</td>"
      + '<td class="num">' + esc(fmtTokens(g.reasoning)) + "</td>"
      + "</tr>";
  }).join("");
}

function paintTop() {
  const box = $("usage-page-top");
  const caption = $("usage-page-caption");
  if (!box) return;
  const d = USAGE.data || {};
  const sessions = d.top_sessions || [];
  if (caption) {
    caption.textContent = (d.since ? "since " + d.since : "all time")
      + (d.totals ? " · " + (d.totals.sessions || 0) + " session(s)" : "");
  }
  if (!sessions.length) {
    box.innerHTML = '<div class="muted">Nothing recorded yet.</div>';
    return;
  }
  box.innerHTML = sessions.map(function (s) {
    const where = [s.repo, s.task_id].filter(Boolean).join(" / ") || "unattributed";
    return '<div class="digest-row">'
      + "<span><b>" + esc(s.role || "(unknown)") + "</b>"
      + ' <span class="muted">· ' + esc(where) + "</span>"
      + ' <span class="mono muted">' + esc(s.model || "") + "</span></span>"
      + '<span class="muted">' + esc(fmtMoney(s.cost_usd))
      + " · in " + esc(fmtTokens(s.input_tokens))
      + " · out " + esc(fmtTokens(s.output_tokens))
      + (s.created_at ? " · " + esc(localTime(s.created_at)) : "")
      + "</span></div>";
  }).join("");
}

function paint() {
  const d = USAGE.data || {};
  paintStats(d.totals || {});
  paintRows();
  paintTop();
}

async function loadUsage(announce) {
  if (USAGE.loading) return;
  USAGE.loading = true;
  const status = $("usage-page-status");
  if (announce && status) status.textContent = "Loading usage…";
  try {
    USAGE.data = await fetchJSON("/api/usage?days=" + USAGE.days);
    paint();
    if (status) status.textContent = "";
  } catch (e) {
    if (status) status.textContent = "Failed to load usage: " + e.message;
  } finally {
    USAGE.loading = false;
  }
}

function setBreakdown(by) {
  USAGE.by = by;
  const tabs = $("usage-page-tabs");
  if (tabs) {
    tabs.querySelectorAll("button[data-by]").forEach(function (b) {
      if (b.dataset.by === by) b.setAttribute("aria-current", "page");
      else b.removeAttribute("aria-current");
    });
  }
  paintRows();
}

function wireUsage() {
  const days = $("usage-page-days");
  if (days && !days.dataset.wired) {
    days.dataset.wired = "1";
    days.value = String(USAGE.days);
    days.addEventListener("change", function () {
      USAGE.days = Number(days.value) || 0;
      loadUsage(true);
    });
  }

  const refresh = $("usage-page-refresh");
  if (refresh && !refresh.dataset.wired) {
    refresh.dataset.wired = "1";
    refresh.addEventListener("click", function () { loadUsage(true); });
  }

  const tabs = $("usage-page-tabs");
  if (tabs && !tabs.dataset.wired) {
    tabs.dataset.wired = "1";
    tabs.addEventListener("click", function (e) {
      const btn = e.target.closest("button[data-by]");
      if (btn) setBreakdown(btn.dataset.by);
    });
  }

  const open = $("budget-usage-open");
  if (open && !open.dataset.wired) {
    open.dataset.wired = "1";
    open.addEventListener("click", function () {
      if (window.WORKBENCH && WORKBENCH.goUsage) WORKBENCH.goUsage();
    });
  }
}

PAGES.usage = {
  onShow: async function () {
    wireUsage();
    await loadUsage(true);
  },
  onTick: loadUsage,
};
})();
