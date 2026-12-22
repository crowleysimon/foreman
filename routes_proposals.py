"""Proposal, critique and probe routes."""
from __future__ import annotations


def handle_get(req, api, path):
    if path == "/api/auto-answers":
        try:
            records, _bad = api.auto_answer.load_all()
        except (OSError, ValueError) as exc:
            return req._send(500, str(exc).encode("utf-8"), "text/plain")
        return req._json(200, {
            "records": [api.dataclasses.asdict(r) for r in records[:50]],
        })
    if path == "/api/probes":
        return req._json(200, {
            "probes": [api.dataclasses.asdict(p) for p in api._probes_or_warn()],
            # Every registered app, so the Queue can render a probe
            # control even when the app has no queue rows.
            "repos": list(api._registry().names()),
        })
    if path == "/api/proposals":
        q = api.urlparse(req.path).query
        params = api.parse_qs(q)
        filt = params.get("filter", [None])[0]
        try:
            return req._json(200, api._proposals_payload(filt))
        except ValueError as exc:
            return req._send(400, str(exc).encode("utf-8"), "text/plain")
    m = api._CRITIQUE_LIVE_RE.match(path)
    if m:
        cid = m.group(1)
        if (not api._SAFE.match(cid)
                or api.safe_child_path(api.critique.CRITIQUE_DIR, f"{cid}.json") is None):
            return req._send(400, b"bad path", "text/plain")
        c, refusal = api._critique_for_live(cid)
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        payload, refusal = api._live_payload(c.session_id, c.status)
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        return req._json(200, payload)
    m = api._PROBE_LIVE_RE.match(path)
    if m:
        pid = m.group(1)
        if (not api._SAFE.match(pid)
                or api.safe_child_path(api.probe.PROBES_DIR, f"{pid}.json") is None):
            return req._send(400, b"bad path", "text/plain")
        p, refusal = api._probe_for_live(pid)
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        payload, refusal = api._live_payload(p.session_id, p.status)
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        return req._json(200, payload)
    return False


def handle_post(req, api, path):
    if path == "/api/proposals/sync":
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        requested = str(payload.get("repo", "")).strip()
        reg = api._registry()
        if requested and requested not in reg.names():
            return req._send(400, b"unknown repo", "text/plain")
        repos = (requested,) if requested else reg.names()
        new = 0
        try:
            # One pass: the strict store's read-modify-write must not
            # interleave with another sync, an approve, or an ingestion.
            with api._PROPOSALS_LOCK:
                for repo in repos:
                    decisions = [d for rid in api._run_ids()
                                 for d in api.DecisionStore(rid).all()
                                 if d.kind == "feature" and d.app == repo]
                    new += api.proposals.sync_from_decisions(
                        repo, decisions, api._runs_dir())
                body = {"new": new, **api._proposals_payload()}
        except ValueError as exc:
            return req._send(400, str(exc).encode("utf-8"), "text/plain")
        return req._json(200, body)
    if path == "/api/probes/start":
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        repo = str(payload.get("repo", ""))
        reg = api._registry()
        if repo not in reg.names():
            return req._send(404, b"unknown repo", "text/plain")
        if not api.ensure_service():
            return req._send(503, b"OpenCode service unavailable", "text/plain")
        import contextlib
        import emu_gate
        import opencode_client
        # Check-and-start is one step: two POSTs racing the same app, or
        # one device under two apps, must not both create sessions.
        with api._PROBE_LOCK:
            active = api.probe.active_for(repo)
            if active is not None:
                return req._send(409, f"{repo}: a probe is already "
                                      f"{active.status}".encode(), "text/plain")
            override = str(payload.get("serial", "")) or api._PROBE_SERIAL
            serial = api.probe.serial_for(repo, reg, override)
            emu_serial = api.probe.DEFAULT_SERIAL
            blocker = api._probe_serial_in_use(serial, reg, override)
            if blocker:
                return req._send(
                    409, f"{repo}: {blocker} is already probing "
                         f"{serial}".encode(), "text/plain")
            if serial == emu_serial:
                busy_reason = emu_gate.emulator_busy(emu_serial)
                if busy_reason:
                    return req._send(
                        409, f"{repo}: {emu_serial} is busy ({busy_reason})".encode(),
                        "text/plain")
            if api._INSTALL_JOB["id"]:
                return req._send(409, f"{repo}: done working is running "
                                      f"({api._INSTALL_JOB['id']})".encode(),
                                  "text/plain")
            reason = api._repo_busy_reason(repo)
            if reason:
                return req._send(409, f"{repo}: {reason}; probe not "
                                      f"started".encode(), "text/plain")
            entry = reg.apps[repo]
            if not entry.package:
                return req._send(409, f"{repo}: no package in the "
                                      f"registry".encode(), "text/plain")
            app_path = api.app_root(repo)
            pkg = api.registry.debug_package(entry.package)
            fell_back = False
            with contextlib.ExitStack() as lease_stack:
                if serial == emu_serial:
                    try:
                        lease_stack.enter_context(
                            emu_gate.acquire_emulator_lease(
                                emu_serial, f"probe-start:{repo}", blocking=False
                            )
                        )
                    except BlockingIOError as lease_exc:
                        return req._send(
                            409, f"{repo}: {emu_serial} is busy ({lease_exc})".encode(),
                            "text/plain")
                try:
                    pf = api.probe_preflight(repo, app_path, pkg, serial)
                except api.DeviceRefusal as exc:
                    can_fallback = (
                        (not override and serial != emu_serial)
                        or serial == emu_serial
                    )
                    if not can_fallback:
                        return req._send(
                            503, f"probe pre-flight failed: {exc}".encode(),
                            "text/plain")
                    if serial != emu_serial:
                        blocker = api._probe_serial_in_use(emu_serial, reg, "")
                        if blocker:
                            return req._send(
                                409, f"{repo}: handset unavailable and "
                                     f"{blocker} is already probing "
                                     f"{emu_serial}".encode(), "text/plain")
                        try:
                            lease_stack.enter_context(
                                emu_gate.acquire_emulator_lease(
                                    emu_serial, f"probe-start:{repo}", blocking=False
                                )
                            )
                        except BlockingIOError as lease_exc:
                            return req._send(
                                409, f"{repo}: handset unavailable and "
                                     f"{emu_serial} is busy ({lease_exc})".encode(),
                                "text/plain")
                        serial = emu_serial
                        fell_back = True
                    try:
                        api.ensure_probe_emulator(serial)
                        pf = api.probe_preflight(repo, app_path, pkg, serial)
                    except (api.DeviceRefusal, api.DeviceError, OSError, ValueError) as emu_exc:
                        prefix = (
                            "probe pre-flight failed (handset unavailable; "
                            "emulator fallback failed): "
                            if fell_back else "probe pre-flight failed: "
                        )
                        return req._send(
                            503, f"{prefix}{emu_exc}".encode(), "text/plain")
                except (OSError, ValueError) as exc:
                    return req._send(503, f"probe pre-flight failed: "
                                          f"{exc}".encode(), "text/plain")
                if not pf.ok:
                    return req._send(503, f"probe pre-flight failed: "
                                          f"{pf.note}".encode(), "text/plain")
                try:
                    p = api.probe.start(repo, serial, api.client(), reg.model,
                                    api.probe.new_run_dir(repo), app_path, pkg,
                                    pf.build_sha)
                except (opencode_client.ServiceError,
                        opencode_client.ServiceUnavailable, OSError, ValueError) as exc:
                    return req._send(503, f"probe failed to start: {exc}".encode(),
                                      "text/plain")
                api._ACTIVE_PROBE_SERIALS[p.id] = serial
        return req._json(202, {
            "probe": p.id, "serial": serial, "fallback": fell_back,
        })
    if path == "/api/critiques/start":
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        repo = str(payload.get("repo", ""))
        reg = api._registry()
        if repo not in reg.names():
            return req._send(400, b"unknown repo", "text/plain")
        if not api.ensure_service():
            return req._send(503, b"OpenCode service unavailable", "text/plain")
        active = api.critique.active_for(repo)
        if active is not None:
            return req._send(409, f"{repo}: a critique is already "
                                  f"{active.status}".encode(), "text/plain")
        # A landing claim or active batch owns the repo: a critique
        # session has shell and external_directory access, so one started
        # now could alter the tree being merged and gated. Locking makes
        # the busy read one step; the start itself still happens outside
        # the lock, so the guard stays best-effort, not a claim. A
        # critique is user-initiated: it is never refused by the session
        # cap (it still counts toward it, pausing batch starts while it
        # runs).
        with api._DISPATCH_LOCK:
            if repo in api._busy_repos():
                return req._send(
                    409, f"{repo}: a run is active for this repo".encode(),
                    "text/plain")
        latest = api._latest_bundle(repo)
        if latest is None:
            return req._send(400, f"{repo}: no run bundle to critique"
                              .encode(), "text/plain")
        rid, bundle = latest
        routes: dict[str, int] = {}
        for s in bundle.shots:
            routes[s.route] = routes.get(s.route, 0) + 1
        import opencode_client
        c = None
        tried_free: set[str] = set()
        crit_ref, crit_tier = api.model_pool.resolve_for_role(
            reg, "critique", allow_paid_fallback=True,
        )
        while True:
            try:
                c = api.critique.start(
                    repo, reg.path(repo), rid,
                    [s.name for s in bundle.shots], routes,
                    api.client(), crit_ref,
                    api.critique.CRITIQUE_PERMISSIONS(reg.path(repo)),
                    model_tier=crit_tier, origin="manual",
                )
                break
            except opencode_client.ServiceError as exc:
                kind = api.model_pool.classify_error(str(exc))
                if crit_tier == "free" and api.model_pool.is_failover_error(kind):
                    key = api.registry.format_model(crit_ref)
                    if key:
                        tried_free.add(key)
                    nxt, nxt_tier = api.model_pool.resolve_for_role(
                        reg, "critique", allow_paid_fallback=True, exclude=tried_free,
                    )
                    if nxt is not None and api.registry.format_model(nxt) != key:
                        crit_ref, crit_tier = nxt, nxt_tier
                        continue
                return req._send(503, f"critique failed to start: {exc}".encode(),
                                  "text/plain")
            except (opencode_client.ServiceUnavailable, OSError, ValueError) as exc:
                return req._send(503, f"critique failed to start: {exc}".encode(),
                                  "text/plain")
        return req._json(202, {"critique": c.id})
    m = api._PROPOSAL_ACTION_RE.match(path)
    if m:
        proposal_id = api.unquote(m.group(1))
        action = m.group(2)
        reason = ""
        if action in ("deny", "promote"):
            payload, refusal = req._json_body()
            if refusal is not None:
                return req._send(*refusal, "text/plain")
            reason = str(payload.get("reason", "")).strip()
            if action == "deny" and not reason:
                return req._send(400, b"deny requires a reason", "text/plain")
        # Ids are `repo:proposal:<digest>`; the prefix names the store.
        repo = api._proposal_store_repo(proposal_id)
        if repo not in api._registry().names():
            return req._send(404, b"no such proposal", "text/plain")
        try:
            # The lookup rides inside the lock with the mark: a concurrent
            # ingestion must not hand the queued finding pre-merge refs
            # while the card keeps the merged ones.
            with api._PROPOSALS_LOCK:
                found = next((p for p in api.proposals.load(repo)
                              if p.id == proposal_id), None)
                if found is None:
                    return req._send(404, b"no such proposal", "text/plain")
                if action == "approve":
                    if found.status == "parked-low-value":
                        raise ValueError(
                            "proposals: promote before approving a "
                            "parked-low-value proposal")
                    task_id = api.approve_proposal(found)
                    api.proposals.mark(repo, proposal_id, status="approved",
                                   task_id=task_id, approved_by="manual",
                                   updated=api._now())
                elif action == "promote":
                    api.proposals.mark(repo, proposal_id,
                                   status="open", promote_reason=reason,
                                   updated=api._now())
                else:
                    api.proposals.mark(repo, proposal_id, status="denied",
                                   deny_reason=reason, updated=api._now())
                    if (found.source == "propagation"
                            and (found.promote_reason or "").startswith("pattern:")):
                        pkey = found.promote_reason.split(":", 1)[1]
                        try:
                            api.patterns.deny(
                                pkey, repo, reason,
                                total_siblings=max(1, len(api._registry().names()) - 1),
                            )
                        except ValueError:
                            pass
        except ValueError as exc:
            return req._send(400, str(exc).encode("utf-8"), "text/plain")
        if action == "approve":
            return req._json(202, {"task": task_id})
        return req._json(200, {"ok": True})
    m = api._CRITIQUE_ANSWER_RE.match(path)
    if m:
        cid = m.group(1)
        if (not api._SAFE.match(cid)
                or api.safe_child_path(api.critique.CRITIQUE_DIR, f"{cid}.json") is None):
            return req._send(400, b"bad path", "text/plain")
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        c, refusal = api._critique_for_live(cid)
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        resp, refusal = api._answer_payload(c.session_id, payload)
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        # Record the unblock: the question is the next park (unlikely this
        # instant) or None, and the poll tick settles the status. Reload
        # after the snapshot so a tick's concurrent update is not
        # clobbered by the copy loaded before the answer. If the record
        # was deleted in that window, the reply has still landed: report
        # that success and skip the record write rather than 500.
        question = api._next_question(c.session_id)
        try:
            fresh = api.critique.load(c.id)
        except ValueError:
            return req._json(200, resp)
        api.critique.replace_and_save(fresh, question=question)
        return req._json(200, resp)
    m = api._PROBE_ANSWER_RE.match(path)
    if m:
        pid = m.group(1)
        if (not api._SAFE.match(pid)
                or api.safe_child_path(api.probe.PROBES_DIR, f"{pid}.json") is None):
            return req._send(400, b"bad path", "text/plain")
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        p, refusal = api._probe_for_live(pid)
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        resp, refusal = api._answer_payload(p.session_id, payload)
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        # Record the unblock: the question is the next park (unlikely this
        # instant) or None, and the poll tick settles the status. Reload
        # after the snapshot so a tick's concurrent update is not
        # clobbered by the copy loaded before the answer. If the record
        # was deleted in that window, the reply has still landed: report
        # that success and skip the record write rather than 500.
        question = api._next_question(p.session_id)
        try:
            fresh = api.probe.load(p.id)
        except ValueError:
            return req._json(200, resp)
        api.probe.replace_and_save(fresh, question=question)
        return req._json(200, resp)
    return False


