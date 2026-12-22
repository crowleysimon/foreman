"""Run-bundle review, batch execution, live-session and decision routes."""
from __future__ import annotations


def handle_get(req, api, path):
    if path == "/api/runs":
        out = []
        for rid, b in api._bundles():
            out.append({"run_id": rid, "app": b.meta.app,
                        "source": b.meta.source, "shots": len(b.shots),
                        "started": b.meta.started})
        return req._json(200, out)
    m = api._SHOT_RE.match(path)
    if m:
        rid, name = m.groups()
        if not api._SAFE.match(rid) or not api._SAFE.match(name):
            return req._send(400, b"bad path", "text/plain")
        p = api.safe_child_path(api.appstate.RUNS_DIR, rid, "shots", name)
        if p is None:
            return req._send(400, b"bad path", "text/plain")
        if not p.is_file():
            return req._send(404, b"no such shot", "text/plain")
        return req._file(p, "image/png")
    m = api._RUN_RE.match(path)
    if m:
        rid = m.group(1)
        root = api.safe_child_path(api.appstate.RUNS_DIR, rid)
        if root is None:
            return req._send(400, b"bad path", "text/plain")
        if not root.is_dir():
            return req._send(404, b"no such run", "text/plain")
        try:
            b = api.read_bundle(root)
        except ValueError as exc:
            return req._send(400, str(exc).encode("utf-8"), "text/plain")
        prev = api._previous_bundle(rid)
        d = api.diff_bundles(prev, b)
        store = api.DecisionStore(rid)
        session = api.ReviewSession(rid, b, d, store, prev_bundle=prev)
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
            "meta": {"app": b.meta.app, "source": b.meta.source,
                     "build_sha": b.meta.build_sha, "device": b.meta.device,
                     "started": b.meta.started},
            "items": items,
            "progress": list(session.progress(show_unchanged=True)),
        }
        if prev is not None:
            resp["prev_run_id"] = prev.root.name
        return req._json(200, resp)
    if path == "/api/batches":
        out = []
        for bid in api.batch_mod.list_batches():
            try:
                b = api.batch_mod.load(bid)
            except ValueError:
                continue          # a corrupt record is skipped, not fatal
            out.append({
                "id": b.id, "repo": b.repo, "started": b.started,
                "done": sum(1 for e in b.entries if e.status == "done"),
                "failed": sum(1 for e in b.entries if e.status == "failed"),
                "total": len(b.entries),
                "gate_passed": (b.gate or {}).get("passed"),
                "running": any(e.status == "running" for e in b.entries),
                "parked": sum(1 for e in b.entries if e.status == "parked"),
                "needs_answer": any(e.status == "parked" for e in b.entries),
                "entries": [api._entry_summary(e) for e in b.entries],
            })
        return req._json(200, out)
    m = api._BATCH_DIFF_RE.match(path)
    if m:
        bid = m.group(1)
        if (not api._SAFE.match(bid)
                or api.safe_child_path(api.batch_mod.BATCH_DIR, f"{bid}.json") is None):
            return req._send(400, b"bad path", "text/plain")
        commit_params = api.parse_qs(api.urlparse(req.path).query).get("commits", [""])
        raw_tokens = [c.strip() for raw in commit_params for c in raw.split(",") if c.strip()]
        if any(not api._SHA_RE.match(c) for c in raw_tokens):
            return req._send(400, b"invalid commit sha", "text/plain")
        wanted = raw_tokens[:20]
        try:
            b = api.batch_mod.load(bid)
        except ValueError:
            return req._send(404, b"no such batch", "text/plain")
        try:
            root = api.app_root(b.repo)
        except ValueError:
            return req._send(404, b"no such repo", "text/plain")
        if not root.is_dir():
            return req._send(404, b"no such repo", "text/plain")
        out: list[str] = []
        for c in wanted:
            p = api.subprocess.run(
                ["git", "-C", str(root), "show", "--stat", "--patch",
                 "--end-of-options", c, "--"],
                capture_output=True, text=True)
            out.append(p.stdout or p.stderr)
        body = ("\n".join(out) or "(no commits recorded for this batch)").encode("utf-8")
        return req._send(200, body, "text/plain")
    m = api._BATCH_RE.match(path)
    if m:
        bid = m.group(1)
        if (not api._SAFE.match(bid)
                or api.safe_child_path(api.batch_mod.BATCH_DIR, f"{bid}.json") is None):
            return req._send(400, b"bad path", "text/plain")
        try:
            b = api.batch_mod.load(bid)
        except ValueError:
            return req._send(404, b"no such batch", "text/plain")
        return req._json(200, {
            "id": b.id, "repo": b.repo, "started": b.started,
            "gate": b.gate,
            "entries": [{"task_id": e.task_id, "status": e.status,
                         "note": e.note, "proof": e.proof,
                         "session_id": e.session_id, "question": e.question,
                         "cost": e.cost, "attempts": e.attempts,
                         "last_activity": e.last_activity,
                         "parked_at": e.parked_at,
                         "signals": [{"level": s.level, "text": s.text}
                                     for s in e.risk()]}
                        for e in b.entries],
        })
    m = api._LIVE_RE.match(path)
    if m:
        bid, task_id = m.groups()
        task_id = api.unquote(task_id)
        if (not api._SAFE.match(bid)
                or api.safe_child_path(api.batch_mod.BATCH_DIR, f"{bid}.json") is None
                or not task_id or task_id in (".", "..") or "\x00" in task_id):
            return req._send(400, b"bad path", "text/plain")
        entry, refusal = api._live_entry(bid, task_id)
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        payload, refusal = api._live_payload(entry.session_id, entry.status)
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        return req._json(200, payload)
    return False


def handle_post(req, api, path):
    if path == "/api/batches/dispatch":
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        reg = api._registry()
        if payload.get("all"):
            if not api.ensure_service():
                return req._send(503, b"OpenCode service unavailable",
                                  "text/plain")
            return req._json(202, api._dispatch_all(reg))
        repo = str(payload.get("repo", ""))
        if repo not in reg.names():
            return req._send(400, b"unknown repo", "text/plain")
        if not api.ensure_service():
            return req._send(503, b"OpenCode service unavailable", "text/plain")
        wanted = set(payload.get("tasks") or [])
        with api._DISPATCH_LOCK:
            if repo in api._busy_repos():
                return req._send(409, f"{repo}: a batch is already active"
                                  .encode(), "text/plain")
            tasks = api.load_queue(repo)
            if wanted:
                # `blocked` is not a verdict: it means the task's starts
                # kept being refused. The human's explicit re-run revives
                # it and resets the start-attempt counter, so the flow has
                # a way out of its own safety stop. `done` and `rejected`
                # are the task's final word and stay refused.
                verdicts = [t for t in tasks
                            if t.id in wanted and t.status in api.TERMINAL
                            and t.status != "blocked"]
                if verdicts:
                    named = ", ".join(f"{t.id} ({t.status})" for t in verdicts)
                    return req._send(
                        400,
                        f"cannot re-run terminal task(s): {named}".encode(),
                        "text/plain")
                revived = [t for t in tasks
                           if t.id in wanted and t.status == "blocked"]
                for t in revived:
                    api.advance(repo, t.id, "pending", attempts=0)
                if revived:
                    tasks = api.load_queue(repo)
                pending = [t.id for t in tasks
                           if t.id in wanted and t.status in api._RERUNNABLE]
            else:
                # "Run pending": never resurrect work already under way.
                pending = [t.id for t in tasks if t.status == "pending"]
            if not pending:
                return req._send(400, b"nothing to dispatch", "text/plain")
            b = api.batch_mod.new_batch(repo, pending, api._now(), origin="manual")
            api.batch_mod.save(b)
        # Starting is the poll loop's job, and only its job: the route
        # racing `tick` to start the same queued entry created two
        # sessions for one task. `tick` is single-threaded, and startup
        # reconcile runs before the loop, so nothing else can start an
        # entry. The 202 means "queued", not "running"; `waiting` says the
        # cap is full, so the tick will hold this one back for a slot.
        return req._json(202, {"batch": b.id, "tasks": len(pending),
                                "waiting": api._session_count()
                                           >= reg.max_concurrent})
    m = api._ANSWER_RE.match(path)
    if m:
        bid, task_id = m.groups()
        task_id = api.unquote(task_id)
        if (not api._SAFE.match(bid)
                or api.safe_child_path(api.batch_mod.BATCH_DIR, f"{bid}.json") is None
                or not task_id or task_id in (".", "..") or "\x00" in task_id):
            return req._send(400, b"bad path", "text/plain")
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        entry, refusal = api._live_entry(bid, task_id)
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        resp, refusal = api._answer_payload(entry.session_id, payload)
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        return req._json(200, resp)
    m = api._ABORT_RE.match(path)
    if m:
        bid, task_id = m.groups()
        task_id = api.unquote(task_id)
        if (not api._SAFE.match(bid)
                or api.safe_child_path(api.batch_mod.BATCH_DIR, f"{bid}.json") is None
                or not task_id or task_id in (".", "..") or "\x00" in task_id):
            return req._send(400, b"bad path", "text/plain")
        try:
            b = api.batch_mod.load(bid)
        except ValueError:
            return req._send(404, b"no such batch", "text/plain")
        if not any(e.task_id == task_id for e in b.entries):
            return req._send(404, b"no such task", "text/plain")
        try:
            root = api.app_root(b.repo)
        except ValueError:
            return req._send(404, b"no such repo", "text/plain")
        api.dispatch.abort_entry(bid, task_id, api.client(), root)
        return req._json(200, {"ok": True})
    m = api._DEC_RE.match(path)
    if m:
        rid = m.group(1)
        root = api.safe_child_path(api.appstate.RUNS_DIR, rid)
        if root is None:
            return req._send(400, b"bad path", "text/plain")
        if not root.is_dir():
            return req._send(404, b"no such run", "text/plain")
        try:
            b = api.read_bundle(root)
        except ValueError as exc:
            return req._send(400, str(exc).encode("utf-8"), "text/plain")
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")

        req_shot_id = payload.get("shot_id")
        try:
            shot = next(s for s in b.shots if api.shot_id(rid, s) == req_shot_id)
        except StopIteration:
            # Check if it's a removed shot from the previous bundle.
            shot = None
            prev = api._previous_bundle(rid)
            if prev is not None:
                for s in prev.shots:
                    if api.shot_id(rid, s) == req_shot_id:
                        shot = s
                        break
            if shot is None:
                return req._send(400, b"unknown shot_id", "text/plain")
        try:
            d = api.make_decision(
                shot_id=api.shot_id(rid, shot), run_id=rid, app=b.meta.app,
                route=shot.route, kind=str(payload.get("kind", "")),
                note=str(payload.get("note", "")), at=api._now(),
                target_finding_id=payload.get("target_finding_id"),
            )
        except ValueError as exc:
            return req._send(400, str(exc).encode("utf-8"), "text/plain")
        api.DecisionStore(rid).put(d)
        return req._json(200, {"ok": True, "kind": d.kind})
    return False


