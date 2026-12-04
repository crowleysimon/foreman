/* foreman core: helpers, shared state, the page router, status lines,
   two-step confirms, keyboard dispatch and the poll loop. Loaded first;
   everything here is global on purpose (no modules, no build step). */
"use strict";

const state = {
  page: "review",
  /* The app selection is shared by Review, Queue and Runs; All is the
     no-filter value the Queue/Runs chip rows start on. */
  app: "All",
  review: { runId: null, items: [], pos: 0, showUnchanged: false,
            screensOnly: true, prevRunId: null, probingAll: false },
  queue: {},
  runs: { pos: 0, pane: "", paneTitle: "", liveBatch: null,
          liveOpen: false, activeOnly: true },
  landing: { open: null, pos: 0 },
  proposals: { pos: 0, openOnly: true, activeOnly: true,
               showDecided: false, showAll: false, showFinished: false },
  plans: { items: {}, repos: [] },
};

const PAGES = {};

const $ = (id) => document.getElementById(id);

/* Escape a value for both HTML text and double/single-quoted attributes.
   Question titles and fields originate in the agent's `question` tool, and
   repo/summary/task text is likewise not to be trusted as markup. */
function esc(v) {
  return String(v == null ? "" : v)
    .split("&").join("&amp;")
    .split("<").join("&lt;")
    .split(">").join("&gt;")
    .split('"').join("&quot;")
    .split("'").join("&#39;");
}

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
}

function mono(s) { return el("span", "mono", s); }

/* A dynamically created status line is a polite live region, like the static
   action lines that carry role="status" in the markup. */
function statusEl() {
  const n = el("p", "status-line");
  n.setAttribute("role", "status");
  return n;
}

/* fetch + JSON with the server's error body as the thrown message. */
async function fetchJSON(url, opts) {
  const resp = await fetch(url, opts);
  const text = await resp.text();
  if (!resp.ok) throw new Error(text || resp.statusText);
  if (!text) return null;
  try { return JSON.parse(text); }
  catch (e) { throw new Error("bad JSON from " + url); }
}

/* Whole seconds since an ISO timestamp, as m s (e.g. "3m12s"). */
function elapsed(fromIso) {
  const s = Math.max(0, Math.floor((Date.now() - Date.parse(fromIso)) / 1000));
  return s < 60 ? s + "s" : Math.floor(s / 60) + "m" + (s % 60) + "s";
}

function age(iso) {
  const s = Math.max(0, Math.floor((Date.now() - Date.parse(iso)) / 1000));
  if (s < 45) return "just now";
  if (s < 3600) return Math.round(s / 60) + "m ago";
  if (s < 86400) return Math.round(s / 3600) + "h ago";
  return Math.round(s / 86400) + "d ago";
}

/* Time left until an ISO moment, at the rail badge's scale: "47m",
   "4h 53m", "2d 15h". Never negative. */
function remaining(iso) {
  const s = Math.max(0, Math.floor((Date.parse(iso) - Date.now()) / 60000));
  if (s < 60) return s + "m";
  if (s < 1440) {
    const m = s % 60;
    return Math.floor(s / 60) + "h" + (m ? " " + m + "m" : "");
  }
  const h = Math.floor((s % 1440) / 60);
  return Math.floor(s / 1440) + "d" + (h ? " " + h + "h" : "");
}

/* An ISO stamp in the viewer's own timezone, e.g. "05 Oct, 14:30". The
   server stamps UTC; a value carrying no zone suffix is UTC too, so it gains
   the Z before parsing. A date-only value has no time to show and comes back
   unchanged; so does anything unparseable. */
function localTime(iso) {
  const raw = String(iso == null ? "" : iso);
  const zoned = /(Z|[+-]\d{2}:\d{2})$/i.test(raw);
  if (!raw || (!zoned && raw.indexOf("T") < 0)) return raw;
  const d = new Date(zoned ? raw : raw + "Z");
  if (isNaN(d.getTime())) return raw;
  return d.toLocaleString(undefined, {
    day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit",
  });
}

/* Inline confirm: first click arms the button, the second fires. Never a
   native dialog. The armed state resets after 4 s. */
function twoStep(btn, confirmLabel, fn) {
  if (btn.dataset.confirming) {
    delete btn.dataset.confirming;
    btn.textContent = btn.dataset.label;
    fn();
    return;
  }
  btn.dataset.label = btn.textContent;
  btn.dataset.confirming = "1";
  btn.textContent = confirmLabel;
  setTimeout(() => {
    if (btn.dataset.confirming) {
      delete btn.dataset.confirming;
      btn.textContent = btn.dataset.label;
    }
  }, 4000);
}

/* Every action button disables while its request is in flight. */
async function busy(btn, fn) {
  btn.disabled = true;
  try { return await fn(); } finally { btn.disabled = false; }
}

/* The rail fires a desktop notification only once the browser has granted
   permission; the old app.js asked on the first Run/dispatch. Ask once, on
   the first action that starts work, and only while the browser still says
   "default" -- never nag a human who already declined. */
function requestNotify() {
  if (window.Notification && Notification.permission === "default")
    Notification.requestPermission();
}

/* Action lines are written only by user actions; polls never touch them. */
function setStatus(id, text, kind) {
  const n = $(id);
  n.textContent = text || "";
  n.className = "status-line" + (kind ? " " + kind : "");
}

function showPage(name) {
  state.page = name;
  document.querySelectorAll(".page").forEach((p) => {
    p.hidden = p.id !== "page-" + name;
  });
  document.querySelectorAll(".nav-item").forEach((n) => {
    if (n.dataset.page === name) n.setAttribute("aria-current", "page");
    else n.removeAttribute("aria-current");
  });
  const pg = PAGES[name];
  if (pg && pg.onShow) pg.onShow();
}

/* The one app selection shared across the workbench: choosing an app updates
   state.app and re-renders the active view(s). */
function setApp(app) {
  state.app = app || "All";
  if (window.WORKBENCH && WORKBENCH.onAppChange) {
    WORKBENCH.onAppChange(state.app);
    return;
  }
  const pg = PAGES[state.page];
  if (pg && pg.onShow) pg.onShow();
}

/* Per-page keyboard accelerators; form fields keep their keys, and a held
   modifier belongs to the browser (Ctrl-R must not re-dispatch, ⌘L must not
   open Live). The needs card floats over every page: anything focused inside
   it keeps its keys too, so its row/decision buttons cannot fire the page's
   accelerators (Enter on "Allow once" must answer, not dispatch). */
document.addEventListener("keydown", (e) => {
  const t = e.target;
  if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA"
            || t.tagName === "SELECT")) return;
  if (t && t.closest && t.closest("#needs")) return;
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  if (window.WORKBENCH && WORKBENCH.activeKeyPage)
    state.page = WORKBENCH.activeKeyPage();
  const pg = PAGES[state.page];
  const fn = pg && pg.keys && pg.keys[e.key];
  if (fn) { e.preventDefault(); fn(); }
});

/* A decision creates or changes a Queue task (a confirm) or a Proposals flag;
   the pages that show them should reflect it without a manual Sync click.
   Best effort, debounced per repo: the server merge is idempotent, and a
   failure stays silent here -- the Queue's own Sync button is the visible
   retry with the error text. */
const _queueSyncTimers = {};
function queueSyncSoon(repo) {
  if (!repo) return;
  clearTimeout(_queueSyncTimers[repo]);
  _queueSyncTimers[repo] = setTimeout(() => {
    delete _queueSyncTimers[repo];
    fetch("/api/queue/sync", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ repo: repo }),
    }).catch(() => {});
  }, 1200);
}

/* One shared loop: 2 s while the rail sees live work, 10 s idle. A failed
   tick must never stop the loop (the catch leaves the idle cadence). */
async function tickUI() {
  let active = false;
  try {
    active = await RAIL.refresh();
    if (window.WORKBENCH && WORKBENCH.onTick) {
      await WORKBENCH.onTick();
    } else {
      const pg = PAGES[state.page];
      if (pg && pg.onTick) await pg.onTick();
    }
  } catch (e) { /* a failed tick must never stop the loop */ }
  setTimeout(tickUI, active ? 2000 : 10000);
}

/* The dashboard's own theme: a token switch on <html>, held in local
   storage. Not to be confused with Review's Mode pair -- that one swaps the
   device's screenshots; this paints the viewer's chrome. No saved pick
   falls back to the browser's own light/dark preference. Applied here, at
   script load, ahead of the boot below; the rail button flips it. */
const THEME_KEY = "foreman-theme";

function savedTheme() {
  try {
    const saved = localStorage.getItem(THEME_KEY);
    if (saved === "dark" || saved === "light") return saved;
  } catch (e) { /* storage unavailable; the default stands */ }
  return window.matchMedia
         && matchMedia("(prefers-color-scheme: dark)").matches
    ? "dark" : "light";
}

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  const btn = $("theme-toggle");
  if (btn) btn.textContent = "Theme: " + theme;
}

applyTheme(savedTheme());

document.querySelectorAll(".nav-item").forEach((n) =>
  n.onclick = () => showPage(n.dataset.page));

window.addEventListener("DOMContentLoaded", () => {
  if (window.WORKBENCH && WORKBENCH.boot) WORKBENCH.boot();
  else showPage("review");
  tickUI();
});
