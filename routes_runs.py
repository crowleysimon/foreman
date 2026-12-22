"""Run-bundle review, batch execution, live-session and decision routes."""
from __future__ import annotations

import re
import subprocess
from urllib.parse import parse_qs, unquote, urlparse

import appstate
import batch as batch_mod
import dispatch
from appcontext import AppContext, dispatch_route, safe_child_path
from bundle import shot_id
from decisions import DecisionStore, make_decision
from diff import diff_bundles
from review import ReviewSession
from sweepbridge import STATUSES, TERMINAL, advance, load_queue

_SAFE = re.compile(r"^[A-Za-z0-9._-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{4,40}$")
_RUN_RE = re.compile(r"^/api/runs/([A-Za-z0-9._-]+)$")
_SHOT_RE = re.compile(r"^/api/runs/([A-Za-z0-9._-]+)/shots/([A-Za-z0-9._-]+\.png)$")
_DEC_RE = re.compile(r"^/api/runs/([A-Za-z0-9._-]+)/decisions$")
_BATCH_RE = re.compile(r"^/api/batches/([A-Za-z0-9._-]+)$")
_BATCH_DIFF_RE = re.compile(r"^/api/batches/([A-Za-z0-9._-]+)/diff$")
_ABORT_RE = re.compile(r"^/api/batches/([A-Za-z0-9._-]+)/entries/([^/]+)/abort$")
_LIVE_RE = re.compile(r"^/api/batches/([A-Za-z0-9._-]+)/entries/([^/]+)/live$")
_ANSWER_RE = re.compile(r"^/api/batches/([A-Za-z0-9._-]+)/entries/([^/]+)/answer$")
_RERUNNABLE = frozenset(s for s in STATUSES if s not in TERMINAL)


def _srv():
    import server
    return server


def _get_runs(req, ctx: AppContext):
    out = []
    for rid, b in _srv()._bundles(ctx=ctx):
        out.append({
            "run_id": rid, "app": b.meta.app,
            "source": b.meta.source, "shots": len(b.shots),
            "started": b.meta.started,
        })
    return req._json(200, out)


def _get_shot(req, _ctx: AppContext, match):
    rid, name = match.groups()
    if not _SAFE.match(rid) or not _SAFE.match(name):
        return req._send(400, b"bad path", "text/plain")
    p = safe_child_path(appstate.RUNS_DIR, rid, "shots", name)
    if p is None:
        return req._send(400, b"bad path", "text/plain")
    if not p.is_file():
        return req._send(404, b"no such shot", "text/plain")
    return req._file(p, "image/png")


def _get_run(req, ctx: AppContext, match):
    srv = _srv()
    rid = match.group(1)
    root = safe_child_path(appstate.RUNS_DIR, rid)
    if root is None:
        return req._send(400, b"bad path", "text/plain")
    if not root.is_dir():
        return req._send(404, b"no such run", "text/plain")
    try:
        b = srv.read_bundle(root)
    except ValueError as exc:
        return req._send(400, str(exc).encode("utf-8"), "text/plain")
    prev = srv._previous_bundle(rid, ctx=ctx)
    d = diff_bundles(prev, b)
    store = DecisionStore(rid)
    session = ReviewSession(rid, b, d, store, prev_bundle=prev)
    items = []
    for it in session.items(show_unchanged=True):
        items.append({
            "shot_id": it.shot_id, "index": it.shot.index,
            "name": it.shot.name, "route": it.shot.route,
            "changed": it.changed, "removed": it.removed,
            "note": b.notes.get(it.shot.name, ""),
            "decision": None if it.decision is None else {
                "kind": it.decision.kind, "note": it.decision.note,
            },
        })
    resp = {
        "meta": {
            "app": b.meta.app, "source": b.meta.source,
            "build_sha": b.meta.build_sha, "device": b.meta.device,
            "started": b.meta.started,
        },
        "items": items,
        "progress": list(session.progress(show_unchanged=True)),
    }
    if prev is not None:
        resp["prev_run_id"] = prev.root.name
    return req._json(200, resp)


def _get_batches(req, ctx: AppContext):
    srv = _srv()
    out = []
    for b in ctx.batch_index.all_batches():
        out.append({
            "id": b.id, "repo": b.repo, "started": b.started,
            "done": sum(1 for e in b.entries if e.status == "done"),
            "failed": sum(1 for e in b.entries if e.status == "failed"),
            "total": len(b.entries),
            "gate_passed": (b.gate or {}).get("passed"),
            "running": any(e.status == "running" for e in b.entries),
            "parked": sum(1 for e in b.entries if e.status == "parked"),
            "needs_answer": any(e.status == "parked" for e in b.entries),
            "entries": [srv._entry_summary(e) for e in b.entries],
        })
    return req._json(200, out)


def _get_batch_diff(req, ctx: AppContext, match):
    bid = match.group(1)
    if (not _SAFE.match(bid)
            or safe_child_path(batch_mod.BATCH_DIR, f"{bid}.json") is None):
        return req._send(400, b"bad path", "text/plain")
    commit_params = parse_qs(urlparse(req.path).query).get("commits", [""])
    raw_tokens = [c.strip() for raw in commit_params for c in raw.split(",") if c.strip()]
    if any(not _SHA_RE.match(c) for c in raw_tokens):
        return req._send(400, b"invalid commit sha", "text/plain")
    wanted = raw_tokens[:20]
    try:
        b = batch_mod.load(bid)
    except ValueError:
        return req._send(404, b"no such batch", "text/plain")
    try:
        root = ctx.app_root(b.repo)
    except ValueError:
        return req._send(404, b"no such repo", "text/plain")
    if not root.is_dir():
        return req._send(404, b"no such repo", "text/plain")
    out: list[str] = []
    for c in wanted:
        try:
            p = subprocess.run(
                ["git", "-C", str(root), "show", "--stat", "--patch",
                 "--end-of-options", c, "--"],
                capture_output=True, text=True, timeout=120,
            )
        except subprocess.TimeoutExpired:
            return req._send(504, b"git show timed out", "text/plain")
        out.append(p.stdout or p.stderr)
    body = ("\n".join(out) or "(no commits recorded for this batch)").encode("utf-8")
    return req._send(200, body, "text/plain")


def _get_batch(req, _ctx: AppContext, match):
    bid = match.group(1)
    if (not _SAFE.match(bid)
            or safe_child_path(batch_mod.BATCH_DIR, f"{bid}.json") is None):
        return req._send(400, b"bad path", "text/plain")
    try:
        b = batch_mod.load(bid)
    except ValueError:
        return req._send(404, b"no such batch", "text/plain")
    return req._json(200, {
        "id": b.id, "repo": b.repo, "started": b.started,
        "gate": b.gate,
        "entries": [{
            "task_id": e.task_id, "status": e.status,
            "note": e.note, "proof": e.proof,
            "session_id": e.session_id, "question": e.question,
            "cost": e.cost, "attempts": e.attempts,
            "last_activity": e.last_activity,
            "parked_at": e.parked_at,
            "signals": [{"level": s.level, "text": s.text} for s in e.risk()],
        } for e in b.entries],
    })


def _get_live(req, ctx: AppContext, match):
    srv = _srv()
    bid, task_id = match.groups()
    task_id = unquote(task_id)
    if (not _SAFE.match(bid)
            or safe_child_path(batch_mod.BATCH_DIR, f"{bid}.json") is None
            or not task_id or task_id in (".", "..") or "\x00" in task_id):
        return req._send(400, b"bad path", "text/plain")
    entry, refusal = srv._live_entry(bid, task_id)
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    payload, refusal = srv._live_payload(entry.session_id, entry.status, ctx=ctx)
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    return req._json(200, payload)


def _post_batches_dispatch(req, ctx: AppContext):
    srv = _srv()
    ensure_service = ctx.ensure_service_fn or srv.ensure_service
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    reg = ctx.registry_fn()
    if payload.get("all"):
        if not ensure_service():
            return req._send(503, b"OpenCode service unavailable", "text/plain")
        return req._json(202, srv._dispatch_all(reg, ctx=ctx, orch=req.orch))
    repo = str(payload.get("repo", ""))
    if repo not in reg.names():
        return req._send(400, b"unknown repo", "text/plain")
    if not ensure_service():
        return req._send(503, b"OpenCode service unavailable", "text/plain")
    wanted = set(payload.get("tasks") or [])
    with ctx.dispatch_lock:
        if repo in req.orch.busy_repos():
            return req._send(409, f"{repo}: a batch is already active".encode(), "text/plain")
        tasks = load_queue(repo)
        if wanted:
            verdicts = [
                t for t in tasks
                if t.id in wanted and t.status in TERMINAL and t.status != "blocked"
            ]
            if verdicts:
                named = ", ".join(f"{t.id} ({t.status})" for t in verdicts)
                return req._send(
                    400, f"cannot re-run terminal task(s): {named}".encode(), "text/plain"
                )
            revived = [t for t in tasks if t.id in wanted and t.status == "blocked"]
            for t in revived:
                advance(repo, t.id, "pending", attempts=0)
            if revived:
                tasks = load_queue(repo)
            pending = [t.id for t in tasks if t.id in wanted and t.status in _RERUNNABLE]
        else:
            pending = [t.id for t in tasks if t.status == "pending"]
        if not pending:
            return req._send(400, b"nothing to dispatch", "text/plain")
        b = batch_mod.new_batch(repo, pending, ctx.now_fn(), origin="manual")
        batch_mod.save(b)
    return req._json(202, {
        "batch": b.id, "tasks": len(pending),
        "waiting": req.orch.session_count() >= reg.max_concurrent,
    })


def _post_answer(req, ctx: AppContext, match):
    srv = _srv()
    bid, task_id = match.groups()
    task_id = unquote(task_id)
    if (not _SAFE.match(bid)
            or safe_child_path(batch_mod.BATCH_DIR, f"{bid}.json") is None
            or not task_id or task_id in (".", "..") or "\x00" in task_id):
        return req._send(400, b"bad path", "text/plain")
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    entry, refusal = srv._live_entry(bid, task_id)
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    resp, refusal = srv._answer_payload(entry.session_id, payload, ctx=ctx)
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    return req._json(200, resp)


def _post_abort(req, ctx: AppContext, match):
    bid, task_id = match.groups()
    task_id = unquote(task_id)
    if (not _SAFE.match(bid)
            or safe_child_path(batch_mod.BATCH_DIR, f"{bid}.json") is None
            or not task_id or task_id in (".", "..") or "\x00" in task_id):
        return req._send(400, b"bad path", "text/plain")
    try:
        b = batch_mod.load(bid)
    except ValueError:
        return req._send(404, b"no such batch", "text/plain")
    if not any(e.task_id == task_id for e in b.entries):
        return req._send(404, b"no such task", "text/plain")
    try:
        root = ctx.app_root(b.repo)
    except ValueError:
        return req._send(404, b"no such repo", "text/plain")
    dispatch.abort_entry(bid, task_id, ctx.client_fn(), root)
    return req._json(200, {"ok": True})


def _post_decision(req, ctx: AppContext, match):
    srv = _srv()
    rid = match.group(1)
    root = safe_child_path(appstate.RUNS_DIR, rid)
    if root is None:
        return req._send(400, b"bad path", "text/plain")
    if not root.is_dir():
        return req._send(404, b"no such run", "text/plain")
    try:
        b = srv.read_bundle(root)
    except ValueError as exc:
        return req._send(400, str(exc).encode("utf-8"), "text/plain")
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")

    req_shot_id = payload.get("shot_id")
    try:
        shot = next(s for s in b.shots if shot_id(rid, s) == req_shot_id)
    except StopIteration:
        shot = None
        prev = srv._previous_bundle(rid, ctx=ctx)
        if prev is not None:
            for s in prev.shots:
                if shot_id(rid, s) == req_shot_id:
                    shot = s
                    break
        if shot is None:
            return req._send(400, b"unknown shot_id", "text/plain")
    try:
        d = make_decision(
            shot_id=shot_id(rid, shot), run_id=rid, app=b.meta.app,
            route=shot.route, kind=str(payload.get("kind", "")),
            note=str(payload.get("note", "")), at=ctx.now_fn(),
            target_finding_id=payload.get("target_finding_id"),
        )
    except ValueError as exc:
        return req._send(400, str(exc).encode("utf-8"), "text/plain")
    DecisionStore(rid).put(d)
    return req._json(200, {"ok": True, "kind": d.kind})


GET_EXACT = {
    "/api/runs": _get_runs,
    "/api/batches": _get_batches,
}
GET_PATTERNS = (
    (_SHOT_RE, _get_shot),
    (_RUN_RE, _get_run),
    (_BATCH_DIFF_RE, _get_batch_diff),
    (_BATCH_RE, _get_batch),
    (_LIVE_RE, _get_live),
)

POST_EXACT = {
    "/api/batches/dispatch": _post_batches_dispatch,
}
POST_PATTERNS = (
    (_ANSWER_RE, _post_answer),
    (_ABORT_RE, _post_abort),
    (_DEC_RE, _post_decision),
)


def handle_get(req, ctx: AppContext, path: str) -> bool:
    return dispatch_route(req, ctx, path, GET_EXACT, GET_PATTERNS)


def handle_post(req, ctx: AppContext, path: str) -> bool:
    return dispatch_route(req, ctx, path, POST_EXACT, POST_PATTERNS)
