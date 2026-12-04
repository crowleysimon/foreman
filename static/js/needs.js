(function () {
/* foreman needs: the one global "needs you" card. RAIL.refresh hands every
   overview tick's parked items in; the card floats over every page and
   answers a parked batch entry, critique or probe in place -- it never
   navigates and never deletes a record. A reply posts the identity that was
   displayed, so a park replaced since then is refused, not answered blind.
   The item's row text is set with textContent and the waiting controls are
   built with esc(): a park (app, task, title, action, resources, options)
   must never be treated as markup. */
"use strict";

/* Per-kind routes: one table so the live read and the answer POST for a
   batch entry, a critique, a probe and a repair can never drift apart. */
const ROUTES = {
  batch: (it) => "/api/batches/" + encodeURIComponent(it.id)
    + "/entries/" + encodeURIComponent(it.task),
  critique: (it) => "/api/critiques/" + encodeURIComponent(it.id),
  probe: (it) => "/api/probes/" + encodeURIComponent(it.id),
  repair: (it) => "/api/repairs/" + encodeURIComponent(it.id),
};

/* The identity of a parked item, stable across overview ticks: the kind and
   record id, plus the batch entry's task. */
function keyOf(it) {
  return it.kind + ":" + it.id + (it.task ? ":" + it.task : "");
}

function routeFor(it) {
  return ROUTES[it.kind] ? ROUTES[it.kind](it) : "";
}

function liveURL(it) {
  return routeFor(it) + "/live";
}

function answerURL(it) {
  return routeFor(it) + "/answer";
}

const NEEDS = {
  items: [],
  hiddenByUser: false,
  dismissed: {},        // key -> true: parks a Hide click put away
  open: "",             // the expanded item's key, or ""
  refs: {},             // key -> the item's cached nodes
  settled: {},          // key -> true after an answer lands
  pending: {},          // key -> true while an answer POST is in flight
  loading: {},          // key -> true while a live read is in flight
};

let fieldSeq = 0;

/* One cached node per parked item, so a tick repaints text but never
   detaches a half-typed answer. */
function itemNode(it) {
  const k = keyOf(it);
  let refs = NEEDS.refs[k];
  if (!refs) {
    const section = el("section", "snack-item");
    section.dataset.key = k;
    const row = el("button", "snack-row");
    row.type = "button";
    row.dataset.needs = k;
    row.setAttribute("aria-expanded", "false");
    const label = el("b", "snack-label");
    const title = el("span", "snack-title");
    row.appendChild(label);
    row.appendChild(title);
    const body = el("div", "snack-body");
    body.hidden = true;
    const controls = el("div", "snack-controls");
    const status = statusEl();
    body.appendChild(controls);
    body.appendChild(status);
    section.appendChild(row);
    section.appendChild(body);
    refs = NEEDS.refs[k] = {
      section: section, row: row, label: label, title: title,
      body: body, controls: controls, status: status, identity: null,
    };
  }
  if (refs.label.textContent !== it.app) refs.label.textContent = it.app;
  const sub = " · " + (it.task || it.kind)
    + (it.title ? " — " + it.title : "");
  if (refs.title.textContent !== sub) refs.title.textContent = sub;
  return refs;
}

/* An item the overview no longer lists leaves the card whole; a settled
   answer is forgotten with it, so a later re-park starts fresh. */
function dropItem(k) {
  const refs = NEEDS.refs[k];
  if (refs) refs.section.remove();
  delete NEEDS.refs[k];
  delete NEEDS.settled[k];
  delete NEEDS.pending[k];
  delete NEEDS.loading[k];
  if (NEEDS.open === k) NEEDS.open = "";
}

/* Reconcile the card with the overview list. The card is up while there is
   at least one park the human has not hidden; the count heads the list. */
function paintNeeds() {
  const card = $("needs");
  if (!card) return;
  const list = $("needs-list");
  const count = $("needs-count");
  // The shell is aria-live="polite": write it only when the text changes, or
  // every tick re-announces the same count.
  const text = NEEDS.items.length + " waiting on you";
  if (count && count.textContent !== text) count.textContent = text;
  const keys = {};
  NEEDS.items.forEach((it, i) => {
    const k = keyOf(it);
    keys[k] = true;
    const refs = itemNode(it);
    const at = list.children[i] || null;
    if (at !== refs.section) list.insertBefore(refs.section, at);
    refs.body.hidden = k !== NEEDS.open;
    refs.row.setAttribute("aria-expanded",
                          k === NEEDS.open ? "true" : "false");
    refs.row.classList.toggle("on", k === NEEDS.open);
  });
  Object.keys(NEEDS.refs).forEach((k) => {
    if (!keys[k]) dropItem(k);
  });
  card.hidden = !(NEEDS.items.length && !NEEDS.hiddenByUser);
}

function setItemStatus(key, text, bad, kind) {
  const refs = NEEDS.refs[key];
  if (!refs) return;
  refs.status.textContent = text || "";
  refs.status.className = "status-line" + (bad ? " err" : "");
  refs.status.dataset.kind = kind || "";
}

/* A compact answer form: a field with options is a select, anything else a
   text input. Every value and label is escaped; ids pair label and input. */
function waitingFields(w) {
  return (w.fields || []).map((f) => {
    const opts = f.options || [];
    const fid = "needs-field-" + (++fieldSeq);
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

function permissionBlock(w, key) {
  const resources = (w.resources || [])
    .map((r) => "<code>" + esc(r) + "</code>").join(" ");
  const labels = { once: "Allow once", always: "Always allow",
                   reject: "Deny" };
  const styles = { once: "primary", always: "secondary", reject: "danger" };
  return "<p>permission: <strong>" + esc(w.action) + "</strong> "
    + resources + "</p><p>" + ["once", "always", "reject"].map((d) =>
      '<button class="btn ' + styles[d] + ' needs-perm" data-decision="'
      + esc(d) + '" data-request="' + esc(w.request_id || "")
      + '" data-needs="' + esc(key) + '">' + labels[d] + "</button>").join(" ")
    + "</p>";
}

function autoAnswerHint(aa) {
  if (!aa) return "";
  const reason = aa.verifier_reason || aa.reasoning || "";
  const ans = aa.suggested_answer && typeof aa.suggested_answer === "object"
    ? Object.keys(aa.suggested_answer)
        .map((k) => k + "=" + aa.suggested_answer[k]).join(", ")
    : "";
  if (!reason && !ans) return "";
  return '<div class="aa-hint"><b>Escalated by reviewer:</b> '
    + esc(reason || aa.status || "needs operator")
    + (ans ? '<div class="muted">Suggested: ' + esc(ans) + "</div>" : "")
    + "</div>";
}

/* The waiting controls are the same shapes the pages render; the card owns
   its own class names so its handler never sees a page's click. */
function controlsFor(w, key) {
  if (!w) return "";
  if (w.kind === "question") {
    return '<div class="ask"><p class="muted">'
      + esc(w.title || "needs an answer") + "</p>"
      + '<div class="aa-hint-slot">' + autoAnswerHint(w.auto_answer) + "</div>"
      + waitingFields(w)
      + '<p><button class="btn primary needs-form" data-form="'
      + esc(w.form_id || "") + '" data-needs="' + esc(key)
      + '">Submit</button></p></div>';
  }
  return '<div class="ask">' + permissionBlock(w, key) + "</div>";
}

/* Repaint the expanded item in place. The waiting controls are rebuilt only
   when the waiting identity changes: rebuilding them on every tick would
   wipe typed text, reset a select and submit the repainted DOM. A settled
   item keeps watching: the server leaves the record parked while it replaces
   the question, so a different form/request is a new park and clears the
   mark. */
function updateItem(key, live) {
  const refs = NEEDS.refs[key];
  if (!refs) return;
  const waiting = live.waiting || null;
  const identity = waiting
    ? waiting.kind + ":" + (waiting.form_id || waiting.request_id || "")
    : "";
  if (NEEDS.settled[key]) {
    // The answered park is over. Only a genuinely new waiting identity (a
    // same-key replacement the next read caught) clears the settled mark;
    // the answered question vanishing leaves the "answered" line standing.
    if (!waiting || identity === refs.identity) return;
    delete NEEDS.settled[key];
    delete NEEDS.dismissed[key];
  }
  // A successful read clears a live-read error; an answer-stage refusal is
  // not the poll's to clear, or a read success would wipe the evidence.
  if (refs.status.dataset.kind !== "answer")
    setItemStatus(key, "", false);
  if (refs.identity !== identity) {
    refs.identity = identity;
    setItemStatus(key, "", false);
    refs.controls.innerHTML = controlsFor(waiting, key);
  } else if (waiting && waiting.kind === "question" && waiting.auto_answer) {
    const slot = refs.controls.querySelector(".aa-hint-slot");
    const nextHint = autoAnswerHint(waiting.auto_answer);
    if (slot && slot.innerHTML !== nextHint) slot.innerHTML = nextHint;
  }
  if (!waiting)
    setItemStatus(key,
                  "nothing waiting — the owning page's tick will settle it",
                  false);
}

/* One live read for the expanded item; a failure names the error on the item
   and the next RAIL.refresh tick retries. A second read cannot stack. */
async function loadLive(key, it) {
  if (NEEDS.loading[key]) return;
  NEEDS.loading[key] = true;
  let live = null;
  let err = "";
  try {
    const resp = await fetch(liveURL(it));
    const text = await resp.text();
    if (resp.ok) {
      try { live = JSON.parse(text); }
      catch (exc) { err = "live read returned bad JSON"; }
    } else {
      err = "live fetch failed: " + text;
    }
  } catch (exc) {
    err = "live unreachable: " + exc.message;
  }
  delete NEEDS.loading[key];
  if (NEEDS.open !== key) return;
  if (!live) {
    // A settled item keeps its "answered" line: the reply landed, and this
    // read was only watching for a replacement park.
    if (!NEEDS.settled[key]) setItemStatus(key, err, true);
    return;
  }
  updateItem(key, live);
}

/* Every overview tick re-reads the expanded item, so a failed read retries
   and an answer that landed elsewhere is reconciled without a click. A
   settled item is read too: the record stays parked while the service
   replaces the question, and only the read can tell that apart. */
function paintLandingControls(key, it) {
  const refs = NEEDS.refs[key];
  if (!refs) return;
  const st = it.task || "";
  const app = it.app || "";
  const identity = "landing:" + st + ":" + (it.title || "");
  if (NEEDS.settled[key]) {
    if (identity === refs.identity) return;
    delete NEEDS.settled[key];
    delete NEEDS.dismissed[key];
  }
  if (refs.identity === identity) return;
  refs.identity = identity;
  let btns = "";
  if (st === "held") {
    btns = '<button class="btn primary needs-land-act" type="button" ' +
      'data-act="approve" data-app="' + esc(app) + '" data-needs="' +
      esc(key) + '">Approve & Land</button> ';
  } else {
    btns = '<button class="btn primary needs-land-act" type="button" ' +
      'data-act="retry" data-app="' + esc(app) + '" data-needs="' +
      esc(key) + '">Retry auto-land</button> ';
  }
  btns += '<button class="btn danger needs-land-act" type="button" ' +
    'data-act="discard-branch" data-app="' + esc(app) + '" data-needs="' +
    esc(key) + '">Discard branch</button>';
  refs.controls.innerHTML = '<div class="ask"><p class="muted">' +
    esc(it.title || st) + "</p><p>" + btns + "</p></div>";
  setItemStatus(key, "", false);
}

async function runLandingNeed(btn) {
  const key = btn.dataset.needs;
  const app = btn.dataset.app || "";
  const act = btn.dataset.act || "";
  if (!key || !app || NEEDS.pending[key]) return;
  const go = async () => {
    NEEDS.pending[key] = true;
    setItemStatus(key, "", false);
    const url = act === "discard-branch"
      ? "/api/repos/" + encodeURIComponent(app) + "/discard-branch"
      : "/api/repos/" + encodeURIComponent(app) + "/land";
    const body = act === "approve" ? { approve_significant: true }
      : act === "retry" ? { retry_autoland: true } : {};
    try {
      const resp = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const text = await resp.text();
      if (!resp.ok) {
        setItemStatus(key, "action refused: " + text, true, "answer");
        return;
      }
      NEEDS.settled[key] = true;
      const fresh = NEEDS.refs[key];
      if (fresh) {
        fresh.controls.innerHTML = "";
        fresh.row.focus();
      }
      setItemStatus(key, "queued", false);
      RAIL.refresh().catch(() => {});
    } catch (err) {
      setItemStatus(key, "action failed: " + err.message, true, "answer");
    } finally {
      delete NEEDS.pending[key];
    }
  };
  if (act === "discard-branch") twoStep(btn, "Confirm discard", go);
  else await go();
}

function loadOpen() {
  const key = NEEDS.open;
  if (!key || NEEDS.loading[key]) return;
  const it = NEEDS.items.find((x) => keyOf(x) === key);
  if (!it) return;
  if (it.kind === "landing") { paintLandingControls(key, it); return; }
  loadLive(key, it);
}

function toggleItem(key) {
  if (NEEDS.open === key) {
    NEEDS.open = "";
    paintNeeds();
    return;
  }
  NEEDS.open = key;
  paintNeeds();
  if (!NEEDS.settled[key]) {
    setItemStatus(key, "loading…", false);
    loadOpen();
  }
}

/* Hide puts every park now on the card away; the card stays down until a
   park the human has not hidden arrives. The dismissed entry keeps the title
   it was hidden with, so a replacement park (a changed question under the
   same key) is a new park and may raise the card again. */
function onHide() {
  const wasOpen = NEEDS.open;
  NEEDS.items.forEach((it) => {
    NEEDS.dismissed[keyOf(it)] = { title: it.title || "" };
  });
  NEEDS.hiddenByUser = true;
  NEEDS.open = "";
  paintNeeds();
  // The clicked Hide button is gone with the card: hand focus to the row of
  // the item that was open (the first one otherwise), never the page.
  const refs = NEEDS.refs[wasOpen || (NEEDS.items[0] && keyOf(NEEDS.items[0]))];
  if (refs) refs.row.focus();
}

/* Collect the typed fields by key, refusing an empty one client-side: the
   values stay on screen, as they do for a server refusal. */
function answerForm(btn) {
  const key = btn.dataset.needs;
  const refs = NEEDS.refs[key];
  const answer = {};
  let empty = false;
  if (refs)
    refs.controls.querySelectorAll("input[data-key], select[data-key]")
      .forEach((field) => {
        if (!field.value.trim()) empty = true;
        answer[field.dataset.key] = field.value;
      });
  if (empty) {
    setItemStatus(key, "answer every field before submitting", true);
    return;
  }
  postAnswer(key, { answer: answer, form_id: btn.dataset.form || "" });
}

function onNeedsClick(e) {
  const btn = e.target.closest("button");
  if (!btn) return;
  if (btn.classList.contains("needs-land-act")) {
    runLandingNeed(btn);
    return;
  }
  if (btn.classList.contains("needs-perm")) {
    postAnswer(btn.dataset.needs,
               { decision: btn.dataset.decision,
                 request_id: btn.dataset.request || "" });
    return;
  }
  if (btn.classList.contains("needs-form")) {
    answerForm(btn);
    return;
  }
  if (btn.classList.contains("snack-row")) toggleItem(btn.dataset.needs);
}

/* One reply at a time: a double click must not send a second POST, whose
   409 would paint "answer refused" over the first's success. A refusal
   leaves the rendered controls (and any typed values) in place. */
async function postAnswer(key, body) {
  if (NEEDS.pending[key]) return;
  const it = NEEDS.items.find((x) => keyOf(x) === key);
  if (!it) return;
  NEEDS.pending[key] = true;
  // A fresh submit owns the item's status: it clears the refusal the last
  // read deliberately left standing.
  setItemStatus(key, "", false);
  const refs = NEEDS.refs[key];
  const buttons = refs
    ? Array.from(refs.controls.querySelectorAll("button")) : [];
  buttons.forEach((b) => { b.disabled = true; });
  try {
    let resp;
    try {
      resp = await fetch(answerURL(it), {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
    } catch (err) {
      setItemStatus(key, "answer failed: " + err.message, true, "answer");
      return;
    }
    const text = await resp.text();
    if (!resp.ok) {
      // The refusal is shown on the item and the rendered controls stay put:
      // typed values survive for a look or a retry. A 409 means the park has
      // moved on; re-read now so the replacement replaces the stale controls
      // without waiting out the tick (the Runs live pane's 409 precedent).
      setItemStatus(key, "answer refused: " + text, true, "answer");
      if (resp.status === 409) loadLive(key, it);
      return;
    }
    // The answer landed: drop the controls at once so a double click cannot
    // resubmit a stale identity, mark the item answered and re-read the
    // overview. The owning page's tick settles the record; the item leaves
    // the card on the overview that no longer lists it.
    NEEDS.settled[key] = true;
    const fresh = NEEDS.refs[key];
    if (fresh) {
      fresh.controls.innerHTML = "";
      // The clicked button was just detached: keep the keyboard on the
      // item's row instead of dropping focus to the page.
      fresh.row.focus();
    }
    setItemStatus(key, "answered", false);
    RAIL.refresh().catch(() => {});
  } finally {
    delete NEEDS.pending[key];
    // A failed reply leaves the controls in place: re-enable them so the
    // human can retry. After a success they are detached, harmlessly.
    buttons.forEach((b) => { b.disabled = false; });
  }
}

/* RAIL.refresh hands the whole parked list in on every tick. Rows are keyed
   so typed answers survive; dismissal is per key and a park that stops
   waiting stops being dismissed history, so a re-park raises the card. */
function updateNeeds(items) {
  NEEDS.items = Array.isArray(items) ? items : [];
  const present = {};
  NEEDS.items.forEach((it) => {
    const k = keyOf(it);
    present[k] = true;
    // A park whose title changed under the same key is a replacement, not
    // the park the human hid: it may raise the card again.
    if (NEEDS.dismissed[k] !== undefined
        && NEEDS.dismissed[k].title !== (it.title || ""))
      delete NEEDS.dismissed[k];
  });
  Object.keys(NEEDS.dismissed).forEach((k) => {
    if (!present[k]) delete NEEDS.dismissed[k];
  });
  if (NEEDS.items.some((it) => !NEEDS.dismissed[keyOf(it)]))
    NEEDS.hiddenByUser = false;
  paintNeeds();
  if (NEEDS.open) loadOpen();
}

const card = $("needs");
if (card) card.addEventListener("click", onNeedsClick);
const hide = $("needs-hide");
if (hide) hide.addEventListener("click", onHide);

NEEDS.update = updateNeeds;
window.NEEDS = NEEDS;
})();
