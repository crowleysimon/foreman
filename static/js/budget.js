(function () {
"use strict";

function pct(val, max) {
  if (!max || max <= 0) return 0;
  return Math.max(0, Math.min(100, Math.round((Number(val || 0) / Number(max)) * 100)));
}

function fmtReset(iso) {
  if (!iso) return "";
  try {
    return "resets " + remaining(iso);
  } catch (e) {
    return "";
  }
}

function paintMeter(barId, valId, subId, text, subText, percent, warn) {
  const v = $(valId);
  if (v) v.textContent = text;
  const s = subId ? $(subId) : null;
  if (s) s.textContent = subText || "";
  const b = $(barId);
  if (b) {
    b.value = Math.max(0, Math.min(100, Math.round(Number(percent || 0))));
    b.classList.toggle("meter-warn", !!warn);
  }
}

function paintAutopilot(data) {
  if (!data || !data.config) return;
  const cfg = data.config;
  const q = data.quota || {};
  const usesGo = data.uses_opencode_go !== false;
  const chip = $("ap-state");
  if (chip) {
    chip.textContent = data.reason || (data.allowed ? "active" : "disabled");
    chip.className = "chip " + (data.shift_mode === "full" ? "ok"
      : (data.shift_mode === "free_only" ? "warn" : (cfg.enabled ? "warn" : "dim")));
  }

  const banner = $("ap-quota-banner");
  if (banner) {
    if (usesGo && q.available === false) {
      const modeDesc = data.shift_mode === "free_only" ? "running in free-only safe mode" : "paid work paused";
      banner.textContent = "OpenCode Go quota unavailable — " + modeDesc + " (" + (q.reason || "unreachable") + ").";
      banner.hidden = false;
    } else if (!usesGo) {
      banner.textContent = "OpenCode Go quota is informational only (configured executor/reviewer is not on opencode-go).";
      banner.hidden = false;
    } else {
      banner.textContent = "";
      banner.hidden = true;
    }
  }

  const roll = q.rolling || {};
  const wk = q.weekly || {};
  const mo = q.monthly || {};
  const diskFree = data.disk_free_gb != null ? Number(data.disk_free_gb) : null;
  const minDisk = Number(cfg.min_free_gb || 0);

  if (q.available) {
    const rPct = Number(roll.percent || 0);
    const rMax = Number(roll.today_ceiling_pct != null ? roll.today_ceiling_pct : 60);
    paintMeter(
      "ap-bar-rolling", "ap-val-rolling", "ap-sub-rolling",
      rPct.toFixed(0) + "% / " + rMax.toFixed(0) + "% max",
      "reserve " + Number(roll.reserve_pct || 0).toFixed(0) + "% · " + fmtReset(roll.resets_at),
      rPct, !!roll.blocked
    );

    const wPct = Number(wk.percent || 0);
    const wCeil = Number(wk.today_ceiling_pct || 0);
    paintMeter(
      "ap-bar-weekly", "ap-val-weekly", "ap-sub-weekly",
      wPct.toFixed(0) + "% · today ≤ " + wCeil.toFixed(1) + "%",
      "reserve " + Number(wk.reserve_pct || 0).toFixed(1) + "% · " + fmtReset(wk.resets_at),
      wPct, !!wk.blocked
    );

    const mPct = Number(mo.percent || 0);
    const mCeil = Number(mo.today_ceiling_pct || 0);
    paintMeter(
      "ap-bar-monthly", "ap-val-monthly", "ap-sub-monthly",
      mPct.toFixed(0) + "% · today ≤ " + mCeil.toFixed(1) + "%",
      "reserve " + Number(mo.reserve_pct || 0).toFixed(1) + "% · " + fmtReset(mo.resets_at),
      mPct, !!mo.blocked
    );
  } else {
    paintMeter("ap-bar-rolling", "ap-val-rolling", "ap-sub-rolling", "—", "quota unavailable", 0, true);
    paintMeter("ap-bar-weekly", "ap-val-weekly", "ap-sub-weekly", "—", "quota unavailable", 0, true);
    paintMeter("ap-bar-monthly", "ap-val-monthly", "ap-sub-monthly", "—", "quota unavailable", 0, true);
  }

  if (diskFree != null) {
    const diskRatio = minDisk > 0 ? Math.min(100, Math.round((diskFree / (minDisk * 4)) * 100)) : 80;
    paintMeter(
      "ap-bar-disk", "ap-val-disk", "ap-sub-disk",
      diskFree.toFixed(1) + " GiB",
      "min " + minDisk.toFixed(0) + " GiB",
      diskRatio, diskFree <= minDisk * 1.2
    );
  }

  const usage = $("ap-usage");
  if (usage) {
    if (q.available) {
      usage.textContent = "Go quota: 5h " + Number(roll.percent || 0).toFixed(0) + "% · Wk "
        + Number(wk.percent || 0).toFixed(0) + "% · Mo " + Number(mo.percent || 0).toFixed(0)
        + "% (today's monthly pace +" + Number(mo.daily_allowance_pct || 0).toFixed(1) + "%)";
    } else {
      usage.textContent = "Go quota: unavailable (" + (data.shift_mode === "free_only" ? "free-only safe mode" : "paused") + ")";
    }
  }
  const disk = $("ap-disk");
  if (disk && diskFree != null) {
    disk.textContent = "disk: " + diskFree.toFixed(1) + " GiB free";
  }

  const topDot = $("top-ap-dot");
  const sysDot = $("sys-dot");
  const dotCls = "dot " + (data.shift_mode === "full" ? "ok"
    : (data.shift_mode === "free_only" ? "warn" : (cfg.enabled ? "warn" : "idle")));
  if (topDot) topDot.className = dotCls;
  if (sysDot) sysDot.className = dotCls;
  const topText = $("top-ap-text");
  if (topText) {
    const prefix = !cfg.enabled ? "Autopilot off"
      : (data.shift_mode === "free_only" ? "Autopilot (free-only)" : "Autopilot");
    const qStr = q.available
      ? " · 5h " + Number(roll.percent || 0).toFixed(0) + "% · Wk "
        + Number(wk.percent || 0).toFixed(0) + "% · Mo " + Number(mo.percent || 0).toFixed(0) + "%"
      : " · quota n/a";
    topText.textContent = prefix + qStr + (diskFree != null ? " · " + diskFree.toFixed(1) + " GiB" : "");
  }

  const reserveInput = $("ap-reserve-pct");
  if (reserveInput && document.activeElement !== reserveInput && cfg.user_reserve_pct != null) {
    reserveInput.value = String(Math.round(Number(cfg.user_reserve_pct)));
  }

  const note = $("ap-note");
  if (note) {
    note.textContent = cfg.enabled
      ? "Autopilot dispatches pending bugs and approved proposals, auto-answers routine questions, and auto-lands via 4-tier verification."
      : "Autopilot is off. Toggle on to run bounded bug-fixing, scheduled budget triage, and idle emulator-5554 hunting.";
  }
  const pairs = [
    ["ap-enabled", cfg.enabled],
    ["ap-off-peak", cfg.off_peak_only],
    ["ap-bugs", cfg.dispatch_bugs],
    ["ap-auto-approve", cfg.auto_approve_reviewed],
    ["ap-hunt", cfg.hunt_enabled],
  ];
  pairs.forEach(function (pair) {
    const box = $(pair[0]);
    if (box) box.checked = !!pair[1];
  });
}

let _apSaving = false;

async function loadAutopilot() {
  if (_apSaving) return;
  try {
    paintAutopilot(await fetchJSON("/api/autopilot"));
  } catch (e) { /* quiet poll failure */ }
}

async function saveAutopilotPatch(patch) {
  const s = $("budget-status");
  if (s) s.textContent = "saving autopilot…";
  _apSaving = true;
  try {
    const data = await fetchJSON("/api/autopilot", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    paintAutopilot(data);
    if (s) s.textContent = "";
  } catch (e) {
    if (s) s.textContent = "autopilot save failed: " + e.message;
    _apSaving = false;
    await loadAutopilot();
    return;
  } finally {
    _apSaving = false;
  }
}

function fmtTokens(n) {
  n = Number(n || 0);
  if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1) + "k";
  return String(Math.round(n));
}

async function loadUsage() {
  const totals = $("usage-totals");
  const list = $("usage-roles");
  const win = $("usage-window");
  try {
    const d = await fetchJSON("/api/usage?days=30");
    const t = (d && d.totals) || {};
    if (win) win.textContent = d.since ? "since " + d.since : "all time";
    if (totals) {
      totals.textContent = (t.sessions || 0) + " sessions · $"
        + Number(t.cost_usd || 0).toFixed(2)
        + " · input " + fmtTokens(t.input)
        + " (" + Math.round(Number(t.cache_share || 0) * 100) + "% cached)"
        + " · output " + fmtTokens(t.output)
        + " · reasoning " + fmtTokens(t.reasoning);
    }
    const roles = (d && d.by_role) || [];
    if (list) {
      if (!roles.length) {
        list.innerHTML = '<div class="muted">No usage recorded yet.</div>';
      } else {
        list.innerHTML = roles.slice(0, 10).map(function (g) {
          return '<div class="digest-row">'
            + '<span class="mono">' + esc(g.key || "(unknown)") + '</span>'
            + '<span class="muted">' + esc(g.sessions) + ' sess · $'
            + esc(Number(g.cost_usd || 0).toFixed(2))
            + ' · in ' + esc(fmtTokens(g.input))
            + ' · out ' + esc(fmtTokens(g.output)) + '</span>'
            + '</div>';
        }).join("");
      }
    }
  } catch (e) {
    if (totals) totals.textContent = "Failed to load usage.";
    if (list) list.innerHTML = "";
  }
}

async function loadBudgetDigests() {
  const box = $("budget-digests");
  const list = $("budget-digests-list");
  try {
    const d = await fetchJSON("/api/digests");
    const runs = (d && d.digests) || [];
    if (box) {
      box.textContent = runs.map(function (r) {
        return (r.id || "") + " — attempted " + (r.attempted || 0)
          + ", approved " + (r.approved || 0);
      }).join("\n");
    }
    if (list) {
      if (!runs.length) {
        list.innerHTML = '<div class="muted">No budget digests yet.</div>';
      } else {
        list.innerHTML = runs.slice(0, 12).map(function (r) {
          return '<div class="digest-row">'
            + '<span class="mono">' + esc(r.id || "") + '</span>'
            + '<span class="muted">attempted ' + esc(r.attempted || 0)
            + ' · approved ' + esc(r.approved || 0) + '</span>'
            + '</div>';
        }).join("");
      }
    }
  } catch (e) {
    if (box) box.textContent = "failed to load digests";
    if (list) list.innerHTML = '<div class="err">Failed to load digests.</div>';
  }
}

function wireBudgetControls() {
  const btn = $("budget-run");
  if (btn && !btn.dataset.wired) {
    btn.dataset.wired = "1";
    btn.addEventListener("click", async function () {
      const s = $("budget-status");
      if (s) s.textContent = "running…";
      try {
        await fetchJSON("/api/budget/run", { method: "POST" });
        if (s) s.textContent = "run complete";
      } catch (e) {
        if (s) s.textContent = "run failed: " + e.message;
      }
      await loadBudgetDigests();
    });
  }
  const toggles = [
    ["ap-enabled", "enabled"],
    ["ap-off-peak", "off_peak_only"],
    ["ap-bugs", "dispatch_bugs"],
    ["ap-auto-approve", "auto_approve_reviewed"],
    ["ap-hunt", "hunt_enabled"],
  ];
  toggles.forEach(function (item) {
    const box = $(item[0]);
    if (box && !box.dataset.wired) {
      box.dataset.wired = "1";
      box.addEventListener("change", function () {
        const patch = {};
        patch[item[1]] = !!box.checked;
        saveAutopilotPatch(patch);
      });
    }
  });
  const reserveInput = $("ap-reserve-pct");
  if (reserveInput && !reserveInput.dataset.wired) {
    reserveInput.dataset.wired = "1";
    reserveInput.addEventListener("change", function () {
      const raw = Number(reserveInput.value);
      const val = Number.isFinite(raw) ? Math.max(0, Math.min(95, raw)) : 40;
      reserveInput.value = String(Math.round(val));
      saveAutopilotPatch({ user_reserve_pct: val });
    });
  }
}

PAGES.budget = {
  onShow: async function () {
    wireBudgetControls();
    await loadAutopilot();
    await loadBudgetDigests();
    await loadUsage();
  },
  onTick: loadAutopilot,
};
})();
