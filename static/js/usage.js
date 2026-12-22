/* foreman usage: the token and cost telemetry page.
   Reads /api/usage and paints totals, a stage/model/repo/tier/source
   breakdown, and the most expensive sessions. Observational only: no
   controls here change orchestration or billing. */
(function () {
"use strict";

const USAGE = { days: 30, by: "role", view: "all", data: null, loading: false };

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

function fmtCost(n) {
  const v = Number(n || 0);
  if (!v) return "$0.00";
  if (v < 0.0001) return "<$0.0001";
  if (v < 0.01) return "$" + v.toFixed(4);
  if (v < 1) return "$" + v.toFixed(3);
  return "$" + v.toFixed(2);
}

function fmtPercent(v) {
  return Math.round(Number(v || 0) * 100) + "%";
}

function fmtDate(iso) {
  const raw = String(iso || "");
  if (!raw) return "";
  if (/^\d{4}-\d{2}-\d{2}$/.test(raw)) {
    const d = new Date(raw + "T00:00:00");
    if (!isNaN(d.getTime())) {
      return d.toLocaleDateString(undefined, {
        day: "numeric", month: "short", year: "numeric",
      });
    }
  }
  return localTime(raw);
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
    ["Recorded cost", fmtMoney(cost)],
    ["Avg recorded / session", fmtMoney(sessions ? cost / sessions : 0)],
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

function paintEstimates() {
  const box = $("usage-estimate-chart");
  if (!box) return;
  const d = USAGE.data || {};
  const all = d.model_costs || [];
  const catalog = d.price_catalog || {};
  const totals = d.totals || {};
  const caption = $("usage-estimate-caption");
  const note = $("usage-estimate-note");
  const paid = all.filter(function (m) { return !m.free; });
  const used = all.filter(function (m) { return m.used; });

  if (caption) {
    const usedPaid = used.filter(function (m) { return !m.free; });
    caption.textContent = all.length
      ? all.length + " reference model(s)"
        + (usedPaid.length ? " · " + usedPaid.length + " used in window" : "")
      : "";
  }
  if (!all.length) {
    box.innerHTML = '<div class="muted">'
      + "No reference model prices could be loaded."
      + "</div>";
    if (note) note.textContent = "";
    return;
  }

  if (note) {
    const bits = [
      "Estimated from " + fmtTokens(totals.input) + " uncached input, "
        + fmtTokens(totals.cache_read || 0) + " cached input, and "
        + fmtTokens(Number(totals.output || 0) + Number(totals.reasoning || 0))
        + " output tokens.",
      "Reference list prices"
        + (catalog.as_of ? " checked " + fmtDate(catalog.as_of) : "")
        + (catalog.stale ? " (stale)" : "") + ".",
      "Reasoning billed as output; cached input uses the model's cache-read rate"
        + " or falls back to input; multi-tier models use their base tier.",
      "Bars use a log scale so cheap and expensive models stay visible.",
    ];
    if (paid.length) {
      const cheapest = paid.reduce(function (a, b) {
        return Number(b.cost_usd) < Number(a.cost_usd) ? b : a;
      });
      const priciest = paid.reduce(function (a, b) {
        return Number(b.cost_usd) > Number(a.cost_usd) ? b : a;
      });
      bits.push("Range: " + fmtCost(cheapest.cost_usd) + " ("
        + (cheapest.name || cheapest.key) + ") to "
        + fmtCost(priciest.cost_usd) + " ("
        + (priciest.name || priciest.key) + ").");
    }
    note.textContent = bits.join(" ");
  }

  const rows = USAGE.view === "used" ? used : all;
  if (!rows.length) {
    box.innerHTML = '<div class="muted">'
      + (USAGE.view === "used"
         ? "No reference model matches the models used in this window."
         : "No models to show in this view.")
      + "</div>";
    return;
  }
  const max = rows.reduce(function (m, r) {
    return Math.max(m, Number(r.cost_usd || 0));
  }, 0);
  const maxLog = Math.log10(1 + max);
  const scrollTop = box.scrollTop;
  box.innerHTML = rows.map(function (m) {
    const cost = Number(m.cost_usd || 0);
    const pct = maxLog > 0
      ? Math.max(0, Math.min(100, (Math.log10(1 + cost) / maxLog) * 100))
      : 0;
    const rates = m.rates || {};
    const tip = (m.key || "")
      + " · input $" + Number(rates.input || 0) + "/M"
      + " · output $" + Number(rates.output || 0) + "/M"
      + " · cache read $" + Number(rates.cache_read || 0) + "/M"
      + (Number(rates.cache_write || 0)
         ? " · cache write $" + Number(rates.cache_write) + "/M" : "")
      + (m.tiered ? " · middle/large-context tiers are higher" : "");
    const cls = "cost-bar-row"
      + (m.used ? " used" : "") + (m.free ? " free" : "");
    return '<div class="' + cls + '" title="' + esc(tip) + '">'
      + '<div class="cost-bar-label">'
      + '<span class="cost-bar-name">' + esc(m.name || m.key) + "</span>"
      + '<span class="cost-bar-sub">' + esc(m.provider || "")
      + (m.used ? ' <span class="cost-used-tag">used</span>' : "")
      + (m.tiered ? ' <span class="cost-tier-tag">base tier</span>' : "")
      + "</span></div>"
      + '<span class="cost-bar-track"><i style="width:'
      + esc(pct.toFixed(2)) + '%"></i></span>'
      + '<span class="cost-bar-val">' + esc(fmtCost(cost)) + "</span>"
      + "</div>";
  }).join("");
  box.scrollTop = scrollTop;
}

function paint() {
  const d = USAGE.data || {};
  paintStats(d.totals || {});
  paintEstimates();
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

  const view = $("usage-estimate-view");
  if (view && !view.dataset.wired) {
    view.dataset.wired = "1";
    view.value = USAGE.view;
    view.addEventListener("change", function () {
      USAGE.view = view.value;
      paintEstimates();
    });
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
