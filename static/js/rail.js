/* foreman rail: the one cheap poll. Reads /api/overview, paints the count
   badges and the running / needs-you strip, and reports whether the UI
   should stay on the 2 s cadence. */
"use strict";

const RAIL = { active: false, needsYou: 0, web: "", deviceErr: "" };

RAIL.refresh = async () => {
  const d = await fetchJSON("/api/overview");
  const setCount = (id, val) => { const n = $(id); if (n) n.textContent = val || ""; };
  setCount("count-queue", d.counts.queue_pending);
  setCount("count-runs", d.counts.runs_active);
  const landAttn = d.counts.landing_attention || 0;
  const unsyncedNotes = d.counts.field_notes_unsynced || 0;
  const landEl = $("count-landing");
  if (landEl) {
    landEl.textContent = landAttn || unsyncedNotes || d.counts.unlanded_commits || "";
    landEl.classList.toggle("warn", landAttn > 0);
  }
  setCount("count-proposals", d.counts.proposals_pending);
  setCount("count-plans", d.counts.plans_open);
  setCount("count-budget", d.counts.budget_active);
  const attnTotal = (d.counts.needs_you || 0)
    + (d.counts.proposals_pending || 0)
    + unsyncedNotes;
  const attnEl = $("count-attention");
  if (attnEl) {
    attnEl.textContent = attnTotal || "";
    attnEl.classList.toggle("warn", (d.counts.needs_you || 0) > 0);
  }
  const attnDot = $("attn-dot");
  if (attnDot) {
    attnDot.className = "dot " + ((d.counts.needs_you || 0) > 0 ? "warn"
      : (attnTotal > 0 ? "ok" : "idle"));
  }
  const landings = d.counts.landings_active || 0;
  const critiques = d.counts.critiques_active || 0;
  const repairs = d.counts.repairs_active || 0;
  const landingNav = document.querySelector('.nav-item[data-page="landing"]');
  if (landingNav) landingNav.classList.toggle("landing", landings > 0);
  const running = d.counts.runs_active + d.counts.probes_active;
  const queued = d.counts.runs_queued || 0;
  $("rail-strip").innerHTML = "";
  $("rail-strip").append(String(running) + " running");
  if (queued)
    $("rail-strip").append(" · " + queued + " waiting");
  if (critiques)
    $("rail-strip").append(" · " + critiques + " critiquing");
  if (repairs)
    $("rail-strip").append(" · " + repairs + " repairing");
  if (landings)
    $("rail-strip").append(" · " + landings + " landing");
  $("rail-strip").append(" · ");
  const you = el("b", "", String(d.counts.needs_you) + " needs you");
  $("rail-strip").append(you);
  $("rail-service").textContent =
    d.opencode === "up" ? "OpenCode up" : "OpenCode down";
  $("rail-service").classList.toggle("err", d.opencode !== "up");
  const price = d.pricing;
  if (price) {
    const over = price.state === "overtime";
    const chip = $("pricing-state");
    chip.textContent = over ? "overtime" : "working hours";
    chip.classList.toggle("warn", over);
    chip.classList.toggle("ok", !over);
    $("pricing-until").textContent = remaining(price.until);
    $("pricing").hidden = false;
  }
  const dv = d.device || {};
  const dbtn = $("device-done");
  if (dbtn) {
    dbtn.disabled = !dv.connected || !!dv.job || !!dv.probe;
    dbtn.title = !dv.connected ? "no device"
      : dv.probe ? dv.probe + " is probing"
      : dv.job ? "done working is running"
      : "remove the debug copies, reinstall the latest releases";
    dbtn.textContent = dv.job ? (dv.job.line || "Working…") : "Done working";
  }
  const dnote = $("device-note");
  if (dnote) dnote.textContent = RAIL.deviceErr || dv.note || "";
  RAIL.web = d.web || "";
  // The needs-you card lists the same parks this poll reports; it keeps its
  // own per-item state and only re-renders what changed.
  NEEDS.update(d.needs_you || []);
  if (d.counts.needs_you > RAIL.needsYou && window.Notification
      && Notification.permission === "granted")
    for (let i = RAIL.needsYou; i < d.counts.needs_you; i++)
      new Notification("foreman: a session needs an answer");
  RAIL.needsYou = d.counts.needs_you;
  RAIL.active = running > 0 || landings > 0 || critiques > 0
    || repairs > 0 || d.counts.needs_you > 0;
  if (window.WORKBENCH && WORKBENCH.onOverview) WORKBENCH.onOverview(d);
  return RAIL.active;
};

/* The Done working button: one click, the server owns the rest. The survey
   poll repaints the button and line within 2 s; an error from the POST shows
   on the device line until the next click. */
const DONE_BTN = $("device-done");
if (DONE_BTN)
  DONE_BTN.addEventListener("click", () => {
    RAIL.deviceErr = "";
    busy(DONE_BTN, async () => {
      try {
        await fetchJSON("/api/device/done-working",
                        {method: "POST",
                         headers: {"Content-Type": "application/json"},
                         body: "{}"});
      } catch (e) { RAIL.deviceErr = String(e.message || e); }
    });
  });

/* The theme toggle: flip the dashboard between light and dark and remember
   the pick; core.js owns the key, the painting and the button's label. */
const THEME_BTN = $("theme-toggle");
if (THEME_BTN)
  THEME_BTN.addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "dark"
      ? "light" : "dark";
    try { localStorage.setItem(THEME_KEY, next); }
    catch (e) { /* the flip works for this visit anyway */ }
    applyTheme(next);
  });

/* The model picker: one global choice for new OpenCode sessions. The
   catalog is read once from /api/models; a change is written straight back
   to foreman.json. Running sessions keep the model they started with. */
const MODEL = {
  current: "", reviewerCurrent: "", classifierCurrent: "", providers: [], ready: false, saving: false,
  freePoolMode: "auto", freePoolDiscovered: [], freePoolExclude: [], freePoolStatus: [],
};

MODEL.split = (ref) => {
  const raw = String(ref || "");
  const hash = raw.indexOf("#");
  const base = hash < 0 ? raw : raw.slice(0, hash);
  return {base: base, variant: hash < 0 ? "" : raw.slice(hash + 1)};
};

MODEL.find = (value) => {
  const base = MODEL.split(value).base;
  for (const p of MODEL.providers)
    for (const m of p.models || [])
      if (p.id + "/" + m.id === base) return m;
  return null;
};

MODEL.note = (text, bad) => {
  const n = $("model-note");
  if (!n) return;
  n.textContent = text;
  n.classList.toggle("err", !!bad);
};

/* Rebuild the variant options for the model now selected. `wanted` is kept
   even when the catalog does not know it, so the current ref never silently
   loses its variant. */
MODEL.paintVariants = (wanted) => {
  const sel = $("model-variant");
  if (!sel) return;
  const m = MODEL.find($("model-select").value);
  const values = m ? (m.variants || []).slice() : [];
  if (wanted && !values.includes(wanted)) values.unshift(wanted);
  sel.innerHTML = "";
  const auto = el("option", "", "default");
  auto.value = "";
  sel.append(auto);
  values.forEach((v) => {
    const opt = el("option", "", v);
    opt.value = v;
    sel.append(opt);
  });
  sel.value = values.includes(wanted) ? wanted : "";
  sel.hidden = values.length === 0;
  sel.disabled = !MODEL.ready || MODEL.saving;
};

/* Paint the model select from the catalog, then the variant select for the
   current ref. `current` is `provider/model[#variant]`. */
MODEL.repaint = (current) => {
  const sel = $("model-select");
  if (!sel) return;
  const picked = MODEL.split(current);
  MODEL.current = current || "";
  sel.innerHTML = "";
  let found = false;
  MODEL.providers.forEach((p) => {
    const group = document.createElement("optgroup");
    group.label = p.id;
    (p.models || []).forEach((m) => {
      const opt = el("option", "", m.name || m.id);
      opt.value = p.id + "/" + m.id;
      if (opt.value === picked.base) found = true;
      group.append(opt);
    });
    if (group.children.length) sel.append(group);
  });
  if (!found && picked.base) {
    const opt = el("option", "", picked.base + " (current)");
    opt.value = picked.base;
    sel.prepend(opt);
  }
  sel.value = picked.base;
  sel.title = MODEL.current || "the model new sessions use";
  sel.disabled = !MODEL.ready || MODEL.saving;
  MODEL.paintVariants(picked.variant);
};

MODEL.paintReviewerVariants = (wanted) => {
  const sel = $("reviewer-model-variant");
  const msel = $("reviewer-model-select");
  if (!sel || !msel) return;
  if (!msel.value) {
    sel.innerHTML = "";
    sel.hidden = true;
    sel.disabled = true;
    return;
  }
  const m = MODEL.find(msel.value);
  const values = m ? (m.variants || []).slice() : [];
  if (wanted && !values.includes(wanted)) values.unshift(wanted);
  sel.innerHTML = "";
  const auto = el("option", "", "default");
  auto.value = "";
  sel.append(auto);
  values.forEach((v) => {
    const opt = el("option", "", v);
    opt.value = v;
    sel.append(opt);
  });
  sel.value = values.includes(wanted) ? wanted : "";
  sel.hidden = values.length === 0;
  sel.disabled = !MODEL.ready || MODEL.saving;
};

MODEL.repaintReviewer = (current) => {
  const sel = $("reviewer-model-select");
  if (!sel) return;
  const picked = MODEL.split(current);
  MODEL.reviewerCurrent = current || "";
  sel.innerHTML = "";
  const same = el("option", "", "Same as executor");
  same.value = "";
  sel.append(same);
  let found = !picked.base;
  MODEL.providers.forEach((p) => {
    const group = document.createElement("optgroup");
    group.label = p.id;
    (p.models || []).forEach((m) => {
      const opt = el("option", "", m.name || m.id);
      opt.value = p.id + "/" + m.id;
      if (opt.value === picked.base) found = true;
      group.append(opt);
    });
    if (group.children.length) sel.append(group);
  });
  if (!found && picked.base) {
    const opt = el("option", "", picked.base + " (current)");
    opt.value = picked.base;
    sel.append(opt);
  }
  sel.value = picked.base;
  sel.title = MODEL.reviewerCurrent || "Same as executor";
  sel.disabled = !MODEL.ready || MODEL.saving;
  MODEL.paintReviewerVariants(picked.variant);
};

MODEL.paintClassifierVariants = (wanted) => {
  const sel = $("classifier-model-variant");
  const msel = $("classifier-model-select");
  if (!sel || !msel) return;
  if (!msel.value) {
    sel.innerHTML = "";
    sel.hidden = true;
    sel.disabled = true;
    return;
  }
  const m = MODEL.find(msel.value);
  const values = m ? (m.variants || []).slice() : [];
  if (wanted && !values.includes(wanted)) values.unshift(wanted);
  sel.innerHTML = "";
  const auto = el("option", "", "default");
  auto.value = "";
  sel.append(auto);
  values.forEach((v) => {
    const opt = el("option", "", v);
    opt.value = v;
    sel.append(opt);
  });
  sel.value = values.includes(wanted) ? wanted : "";
  sel.hidden = values.length === 0;
  sel.disabled = !MODEL.ready || MODEL.saving;
};

MODEL.repaintClassifier = (current) => {
  const sel = $("classifier-model-select");
  if (!sel) return;
  const picked = MODEL.split(current);
  MODEL.classifierCurrent = current || "";
  sel.innerHTML = "";
  const same = el("option", "", "Auto (free pool / executor)");
  same.value = "";
  sel.append(same);
  let found = !picked.base;
  MODEL.providers.forEach((p) => {
    const group = document.createElement("optgroup");
    group.label = p.id;
    (p.models || []).forEach((m) => {
      const opt = el("option", "", m.name || m.id);
      opt.value = p.id + "/" + m.id;
      if (opt.value === picked.base) found = true;
      group.append(opt);
    });
    if (group.children.length) sel.append(group);
  });
  if (!found && picked.base) {
    const opt = el("option", "", picked.base + " (current)");
    opt.value = picked.base;
    sel.append(opt);
  }
  sel.value = picked.base;
  sel.title = MODEL.classifierCurrent || "Auto (free pool / executor)";
  sel.disabled = !MODEL.ready || MODEL.saving;
  MODEL.paintClassifierVariants(picked.variant);
};

MODEL.paintFreePool = () => {
  const box = $("free-pool-list");
  const sum = $("free-pool-summary");
  if (!box) return;
  const excl = new Set(MODEL.freePoolExclude || []);
  const statusByKey = {};
  (MODEL.freePoolStatus || []).forEach((s) => { statusByKey[s.model] = s; });
  const keys = (MODEL.freePoolMode !== "manual" && MODEL.freePoolDiscovered && MODEL.freePoolDiscovered.length)
    ? MODEL.freePoolDiscovered.slice()
    : (MODEL.freePoolStatus || []).map((s) => s.model);
  let availCount = 0;
  let coolCount = 0;
  keys.forEach((k) => {
    if (excl.has(k)) return;
    const st = statusByKey[k];
    if (st && !st.available) coolCount += 1;
    else availCount += 1;
  });
  if (sum) {
    sum.textContent = (MODEL.freePoolMode === "manual" ? "Manual" : "Auto-discovered")
      + " · " + availCount + " ready"
      + (coolCount ? " · " + coolCount + " cooling" : "")
      + (excl.size ? " · " + excl.size + " muted" : "");
  }
  box.innerHTML = "";
  if (!keys.length) {
    box.append(el("div", "muted", "No free models discovered yet."));
    return;
  }
  keys.forEach((key) => {
    const isExcluded = excl.has(key);
    const st = statusByKey[key] || { available: true };
    const row = el("label", "free-pool-row" + (isExcluded ? " is-muted" : ""));
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = !isExcluded;
    cb.disabled = MODEL.saving;
    cb.addEventListener("change", () => MODEL.toggleFreeExclude(key, !cb.checked));
    const dot = el("span", "dot " + (isExcluded ? "idle" : (st.available ? "ok" : "warn")));
    const name = el("span", "mono free-pool-name", key);
    row.append(cb, dot, name);
    if (!isExcluded && !st.available) {
      const rem = st.cooldown_until ? remaining(st.cooldown_until) : "";
      const note = (st.provider_cooldown ? "provider cooldown" : (st.reason || "cooling down"))
        + (rem ? " (" + rem + ")" : "");
      row.append(el("span", "muted free-pool-reason", note));
    }
    box.append(row);
  });
};

MODEL.toggleFreeExclude = async (key, shouldExclude) => {
  if (MODEL.saving) return;
  const next = new Set(MODEL.freePoolExclude || []);
  if (shouldExclude) next.add(key);
  else next.delete(key);
  MODEL.saving = true;
  MODEL.note("saving free pool…");
  try {
    const d = await fetchJSON("/api/models", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({free_pool_exclude: Array.from(next)}),
    });
    MODEL.freePoolExclude = d.free_pool_exclude || [];
    MODEL.freePoolStatus = d.free_pool_status || MODEL.freePoolStatus;
    MODEL.freePoolDiscovered = d.free_pool_discovered || MODEL.freePoolDiscovered;
    MODEL.note("saved · applies to new sessions");
  } catch (e) {
    MODEL.note(String(e.message || e), true);
  } finally {
    MODEL.saving = false;
    MODEL.paintFreePool();
  }
};

MODEL.clearCooldowns = async () => {
  if (MODEL.saving) return;
  MODEL.saving = true;
  MODEL.note("clearing cooldowns…");
  try {
    const d = await fetchJSON("/api/models", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({clear_cooldowns: true}),
    });
    MODEL.freePoolStatus = d.free_pool_status || [];
    MODEL.note("cooldowns cleared");
  } catch (e) {
    MODEL.note(String(e.message || e), true);
  } finally {
    MODEL.saving = false;
    MODEL.paintFreePool();
  }
};

MODEL.paint = (data) => {
  MODEL.providers = data.providers || [];
  MODEL.ready = !data.error;
  MODEL.current = data.current || MODEL.current || "";
  if (Object.prototype.hasOwnProperty.call(data, "reviewer_current"))
    MODEL.reviewerCurrent = data.reviewer_current || "";
  if (Object.prototype.hasOwnProperty.call(data, "classifier_current"))
    MODEL.classifierCurrent = data.classifier_current || "";
  if (data.free_pool_mode) MODEL.freePoolMode = data.free_pool_mode;
  if (Array.isArray(data.free_pool_discovered)) MODEL.freePoolDiscovered = data.free_pool_discovered;
  if (Array.isArray(data.free_pool_exclude)) MODEL.freePoolExclude = data.free_pool_exclude;
  if (Array.isArray(data.free_pool_status)) MODEL.freePoolStatus = data.free_pool_status;
  MODEL.repaint(MODEL.current);
  MODEL.repaintReviewer(MODEL.reviewerCurrent);
  MODEL.repaintClassifier(MODEL.classifierCurrent);
  MODEL.paintFreePool();
  if (data.error) MODEL.note(data.error, true);
  else MODEL.note("applies to new sessions");
};

MODEL.save = async () => {
  const sel = $("model-select");
  const vsel = $("model-variant");
  if (!sel || !vsel || !MODEL.ready || MODEL.saving || !sel.value) return;
  const variant = vsel.hidden ? "" : vsel.value;
  const ref = sel.value + (variant ? "#" + variant : "");
  MODEL.saving = true;
  sel.disabled = true;
  vsel.disabled = true;
  if ($("reviewer-model-select")) $("reviewer-model-select").disabled = true;
  if ($("reviewer-model-variant")) $("reviewer-model-variant").disabled = true;
  if ($("classifier-model-select")) $("classifier-model-select").disabled = true;
  if ($("classifier-model-variant")) $("classifier-model-variant").disabled = true;
  MODEL.note("saving…");
  try {
    const d = await fetchJSON("/api/models", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({model: ref}),
    });
    MODEL.current = d.model || ref;
    MODEL.note("saved · applies to new sessions");
  } catch (e) {
    MODEL.note(String(e.message || e), true);
  } finally {
    MODEL.saving = false;
    MODEL.repaint(MODEL.current);
    MODEL.repaintReviewer(MODEL.reviewerCurrent);
    MODEL.repaintClassifier(MODEL.classifierCurrent);
  }
};

MODEL.saveReviewer = async () => {
  const sel = $("reviewer-model-select");
  const vsel = $("reviewer-model-variant");
  if (!sel || !vsel || !MODEL.ready || MODEL.saving) return;
  const variant = (!sel.value || vsel.hidden) ? "" : vsel.value;
  const ref = sel.value ? (sel.value + (variant ? "#" + variant : "")) : "";
  MODEL.saving = true;
  sel.disabled = true;
  vsel.disabled = true;
  if ($("model-select")) $("model-select").disabled = true;
  if ($("model-variant")) $("model-variant").disabled = true;
  MODEL.note("saving reviewer…");
  try {
    const d = await fetchJSON("/api/models", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({reviewer_model: ref}),
    });
    MODEL.reviewerCurrent = d.reviewer_model || "";
    MODEL.note("saved · applies to new sessions");
  } catch (e) {
    MODEL.note(String(e.message || e), true);
  } finally {
    MODEL.saving = false;
    MODEL.repaint(MODEL.current);
    MODEL.repaintReviewer(MODEL.reviewerCurrent);
    MODEL.repaintClassifier(MODEL.classifierCurrent);
  }
};

MODEL.saveClassifier = async () => {
  const sel = $("classifier-model-select");
  const vsel = $("classifier-model-variant");
  if (!sel || !vsel || !MODEL.ready || MODEL.saving) return;
  const variant = (!sel.value || vsel.hidden) ? "" : vsel.value;
  const ref = sel.value ? (sel.value + (variant ? "#" + variant : "")) : "";
  MODEL.saving = true;
  sel.disabled = true;
  vsel.disabled = true;
  if ($("model-select")) $("model-select").disabled = true;
  if ($("model-variant")) $("model-variant").disabled = true;
  if ($("reviewer-model-select")) $("reviewer-model-select").disabled = true;
  if ($("reviewer-model-variant")) $("reviewer-model-variant").disabled = true;
  MODEL.note("saving classifier…");
  try {
    const d = await fetchJSON("/api/models", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({classifier_model: ref}),
    });
    MODEL.classifierCurrent = d.classifier_model || "";
    MODEL.note("saved · applies to new sessions");
  } catch (e) {
    MODEL.note(String(e.message || e), true);
  } finally {
    MODEL.saving = false;
    MODEL.repaint(MODEL.current);
    MODEL.repaintReviewer(MODEL.reviewerCurrent);
    MODEL.repaintClassifier(MODEL.classifierCurrent);
  }
};

MODEL.load = async () => {
  try {
    MODEL.paint(await fetchJSON("/api/models"));
  } catch (e) {
    MODEL.note(String(e.message || e), true);
    MODEL.repaint(MODEL.current);
    MODEL.repaintReviewer(MODEL.reviewerCurrent);
    MODEL.repaintClassifier(MODEL.classifierCurrent);
  }
};

const MODEL_SEL = $("model-select");
const MODEL_VARIANT_SEL = $("model-variant");
if (MODEL_SEL && MODEL_VARIANT_SEL) {
  MODEL_SEL.addEventListener("change", () => {
    MODEL.paintVariants("");
    MODEL.save();
  });
  MODEL_VARIANT_SEL.addEventListener("change", () => MODEL.save());
  MODEL.load();
}
const REV_MODEL_SEL = $("reviewer-model-select");
const REV_MODEL_VARIANT_SEL = $("reviewer-model-variant");
if (REV_MODEL_SEL && REV_MODEL_VARIANT_SEL) {
  REV_MODEL_SEL.addEventListener("change", () => {
    MODEL.paintReviewerVariants("");
    MODEL.saveReviewer();
  });
  REV_MODEL_VARIANT_SEL.addEventListener("change", () => MODEL.saveReviewer());
}
const CLF_MODEL_SEL = $("classifier-model-select");
const CLF_MODEL_VARIANT_SEL = $("classifier-model-variant");
if (CLF_MODEL_SEL && CLF_MODEL_VARIANT_SEL) {
  CLF_MODEL_SEL.addEventListener("change", () => {
    MODEL.paintClassifierVariants("");
    MODEL.saveClassifier();
  });
  CLF_MODEL_VARIANT_SEL.addEventListener("change", () => MODEL.saveClassifier());
}
const FP_REFRESH = $("free-pool-refresh");
if (FP_REFRESH) FP_REFRESH.addEventListener("click", () => MODEL.load());
const FP_CLEAR = $("free-pool-clear");
if (FP_CLEAR) FP_CLEAR.addEventListener("click", () => MODEL.clearCooldowns());

