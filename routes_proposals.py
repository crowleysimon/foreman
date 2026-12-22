"""Proposal, critique and probe routes."""
from __future__ import annotations

import contextlib
import dataclasses
import re
from urllib.parse import parse_qs, unquote, urlparse

import auto_answer
import critique
import model_pool
import patterns
import probe
import proposals
import registry
from appcontext import AppContext, dispatch_route, safe_child_path
from decisions import DecisionStore
from device import DeviceError, Refusal as DeviceRefusal
from fixqueue import approve_proposal

_SAFE = re.compile(r"^[A-Za-z0-9._-]+$")
_CRITIQUE_LIVE_RE = re.compile(r"^/api/critiques/([A-Za-z0-9._-]+)/live$")
_CRITIQUE_ANSWER_RE = re.compile(r"^/api/critiques/([A-Za-z0-9._-]+)/answer$")
_PROBE_LIVE_RE = re.compile(r"^/api/probes/([A-Za-z0-9._-]+)/live$")
_PROBE_ANSWER_RE = re.compile(r"^/api/probes/([A-Za-z0-9._-]+)/answer$")
_PROPOSAL_ACTION_RE = re.compile(r"^/api/proposals/([^/]+)/(approve|deny|promote)$")


def _srv():
    import server
    return server


def _get_auto_answers(req, _ctx: AppContext):
    try:
        records, _bad = auto_answer.load_all()
    except (OSError, ValueError) as exc:
        return req._send(500, str(exc).encode("utf-8"), "text/plain")
    return req._json(200, {
        "records": [dataclasses.asdict(r) for r in records[:50]],
    })


def _get_probes(req, ctx: AppContext):
    return req._json(200, {
        "probes": [dataclasses.asdict(p) for p in ctx.probes_or_warn()],
        # Every registered app, so the Queue can render a probe control even
        # when the app has no queue rows.
        "repos": list(ctx.registry_fn().names()),
    })


def _get_proposals(req, ctx: AppContext):
    params = parse_qs(urlparse(req.path).query)
    filt = params.get("filter", [None])[0]
    try:
        return req._json(200, _srv()._proposals_payload(filt, ctx=ctx))
    except ValueError as exc:
        return req._send(400, str(exc).encode("utf-8"), "text/plain")


def _get_live_record(req, ctx: AppContext, rec_id: str, store_dir, loader):
    if (not _SAFE.match(rec_id)
            or safe_child_path(store_dir, f"{rec_id}.json") is None):
        return req._send(400, b"bad path", "text/plain")
    record, refusal = loader(rec_id)
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    payload, refusal = _srv()._live_payload(record.session_id, record.status, ctx=ctx)
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    return req._json(200, payload)


def _get_critique_live(req, ctx: AppContext, match):
    return _get_live_record(req, ctx, match.group(1), critique.CRITIQUE_DIR, _srv()._critique_for_live)


def _get_probe_live(req, ctx: AppContext, match):
    return _get_live_record(req, ctx, match.group(1), probe.PROBES_DIR, _srv()._probe_for_live)


def _answer_live_record(req, ctx: AppContext, rec_id: str, store_dir, loader, store_mod):
    srv = _srv()
    if (not _SAFE.match(rec_id)
            or safe_child_path(store_dir, f"{rec_id}.json") is None):
        return req._send(400, b"bad path", "text/plain")
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    record, refusal = loader(rec_id)
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    resp, refusal = srv._answer_payload(record.session_id, payload, ctx=ctx)
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    # Reload after the snapshot so a tick's concurrent update is not clobbered
    # by the copy loaded before the answer.
    question = srv._next_question(record.session_id, ctx=ctx)
    try:
        fresh = store_mod.load(record.id)
    except ValueError:
        return req._json(200, resp)
    store_mod.replace_and_save(fresh, question=question)
    return req._json(200, resp)


def _post_proposals_sync(req, ctx: AppContext):
    srv = _srv()
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    requested = str(payload.get("repo", "")).strip()
    reg = ctx.registry_fn()
    if requested and requested not in reg.names():
        return req._send(400, b"unknown repo", "text/plain")
    repos = (requested,) if requested else reg.names()
    new = 0
    try:
        with ctx.proposals_lock:
            for repo in repos:
                decisions = [d for rid in ctx.run_ids()
                             for d in DecisionStore(rid).all()
                             if d.kind == "feature" and d.app == repo]
                new += proposals.sync_from_decisions(repo, decisions, ctx.runs_dir())
            body = {"new": new, **srv._proposals_payload(ctx=ctx)}
    except ValueError as exc:
        return req._send(400, str(exc).encode("utf-8"), "text/plain")
    return req._json(200, body)


def _post_probes_start(req, ctx: AppContext):
    import emu_gate
    import opencode_client

    srv = _srv()
    ensure_service = ctx.ensure_service_fn or srv.ensure_service
    preflight_fn = ctx.probe_preflight_fn or srv.probe_preflight
    ensure_emu = ctx.ensure_probe_emulator_fn or srv.ensure_probe_emulator

    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    repo = str(payload.get("repo", ""))
    reg = ctx.registry_fn()
    if repo not in reg.names():
        return req._send(404, b"unknown repo", "text/plain")
    if not ensure_service():
        return req._send(503, b"OpenCode service unavailable", "text/plain")
    with ctx.probe_lock:
        active = probe.active_for(repo)
        if active is not None:
            return req._send(409, f"{repo}: a probe is already {active.status}".encode(), "text/plain")
        override = str(payload.get("serial", "")) or ctx.probe_serial
        serial = probe.serial_for(repo, reg, override)
        emu_serial = probe.DEFAULT_SERIAL
        blocker = req.orch.probe_serial_in_use(serial, reg, override)
        if blocker:
            return req._send(
                409, f"{repo}: {blocker} is already probing {serial}".encode(), "text/plain"
            )
        if serial == emu_serial:
            busy_reason = emu_gate.emulator_busy(emu_serial)
            if busy_reason:
                return req._send(
                    409, f"{repo}: {emu_serial} is busy ({busy_reason})".encode(), "text/plain"
                )
        if ctx.install_job["id"]:
            return req._send(
                409, f"{repo}: done working is running ({ctx.install_job['id']})".encode(),
                "text/plain",
            )
        reason = req.orch.repo_busy_reason(repo)
        if reason:
            return req._send(409, f"{repo}: {reason}; probe not started".encode(), "text/plain")
        entry = reg.apps[repo]
        if not entry.package:
            return req._send(409, f"{repo}: no package in the registry".encode(), "text/plain")
        app_path = ctx.app_root(repo)
        pkg = registry.debug_package(entry.package)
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
                        409, f"{repo}: {emu_serial} is busy ({lease_exc})".encode(), "text/plain"
                    )
            try:
                pf = preflight_fn(repo, app_path, pkg, serial)
            except DeviceRefusal as exc:
                can_fallback = (
                    (not override and serial != emu_serial)
                    or serial == emu_serial
                )
                if not can_fallback:
                    return req._send(503, f"probe pre-flight failed: {exc}".encode(), "text/plain")
                if serial != emu_serial:
                    blocker = req.orch.probe_serial_in_use(emu_serial, reg, "")
                    if blocker:
                        return req._send(
                            409,
                            f"{repo}: handset unavailable and {blocker} is already probing {emu_serial}".encode(),
                            "text/plain",
                        )
                    try:
                        lease_stack.enter_context(
                            emu_gate.acquire_emulator_lease(
                                emu_serial, f"probe-start:{repo}", blocking=False
                            )
                        )
                    except BlockingIOError as lease_exc:
                        return req._send(
                            409,
                            f"{repo}: handset unavailable and {emu_serial} is busy ({lease_exc})".encode(),
                            "text/plain",
                        )
                    serial = emu_serial
                    fell_back = True
                try:
                    ensure_emu(serial)
                    pf = preflight_fn(repo, app_path, pkg, serial)
                except (DeviceRefusal, DeviceError, OSError, ValueError) as emu_exc:
                    prefix = (
                        "probe pre-flight failed (handset unavailable; "
                        "emulator fallback failed): "
                        if fell_back else "probe pre-flight failed: "
                    )
                    return req._send(503, f"{prefix}{emu_exc}".encode(), "text/plain")
            except (OSError, ValueError) as exc:
                return req._send(503, f"probe pre-flight failed: {exc}".encode(), "text/plain")
            if not pf.ok:
                return req._send(503, f"probe pre-flight failed: {pf.note}".encode(), "text/plain")
            try:
                p = probe.start(
                    repo, serial, ctx.client_fn(), reg.model,
                    probe.new_run_dir(repo), app_path, pkg, pf.build_sha,
                )
            except (opencode_client.ServiceError,
                    opencode_client.ServiceUnavailable, OSError, ValueError) as exc:
                return req._send(503, f"probe failed to start: {exc}".encode(), "text/plain")
            ctx.active_probe_serials[p.id] = serial
    return req._json(202, {"probe": p.id, "serial": serial, "fallback": fell_back})


def _post_critiques_start(req, ctx: AppContext):
    import opencode_client

    srv = _srv()
    ensure_service = ctx.ensure_service_fn or srv.ensure_service
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    repo = str(payload.get("repo", ""))
    reg = ctx.registry_fn()
    if repo not in reg.names():
        return req._send(400, b"unknown repo", "text/plain")
    if not ensure_service():
        return req._send(503, b"OpenCode service unavailable", "text/plain")
    active = critique.active_for(repo)
    if active is not None:
        return req._send(409, f"{repo}: a critique is already {active.status}".encode(), "text/plain")
    with ctx.dispatch_lock:
        if repo in req.orch.busy_repos():
            return req._send(409, f"{repo}: a run is active for this repo".encode(), "text/plain")
    latest = ctx.latest_bundle(repo)
    if latest is None:
        return req._send(400, f"{repo}: no run bundle to critique".encode(), "text/plain")
    rid, bnd = latest
    routes: dict[str, int] = {}
    for s in bnd.shots:
        routes[s.route] = routes.get(s.route, 0) + 1
    tried_free: set[str] = set()
    crit_ref, crit_tier = model_pool.resolve_for_role(
        reg, "critique", allow_paid_fallback=True,
    )
    while True:
        try:
            c = critique.start(
                repo, reg.path(repo), rid,
                [s.name for s in bnd.shots], routes,
                ctx.client_fn(), crit_ref,
                critique.CRITIQUE_PERMISSIONS(reg.path(repo)),
                model_tier=crit_tier, origin="manual",
            )
            break
        except opencode_client.ServiceError as exc:
            kind = model_pool.classify_error(str(exc))
            if crit_tier == "free" and model_pool.is_failover_error(kind):
                key = registry.format_model(crit_ref)
                if key:
                    tried_free.add(key)
                nxt, nxt_tier = model_pool.resolve_for_role(
                    reg, "critique", allow_paid_fallback=True, exclude=tried_free,
                )
                if nxt is not None and registry.format_model(nxt) != key:
                    crit_ref, crit_tier = nxt, nxt_tier
                    continue
            return req._send(503, f"critique failed to start: {exc}".encode(), "text/plain")
        except (opencode_client.ServiceUnavailable, OSError, ValueError) as exc:
            return req._send(503, f"critique failed to start: {exc}".encode(), "text/plain")
    return req._json(202, {"critique": c.id})


def _post_proposal_action(req, ctx: AppContext, match):
    srv = _srv()
    proposal_id = unquote(match.group(1))
    action = match.group(2)
    reason = ""
    if action in ("deny", "promote"):
        payload, refusal = req._json_body()
        if refusal is not None:
            return req._send(*refusal, "text/plain")
        reason = str(payload.get("reason", "")).strip()
        if action == "deny" and not reason:
            return req._send(400, b"deny requires a reason", "text/plain")
    repo = srv._proposal_store_repo(proposal_id)
    reg = ctx.registry_fn()
    if repo not in reg.names():
        return req._send(404, b"no such proposal", "text/plain")
    try:
        with ctx.proposals_lock:
            found = next((p for p in proposals.load(repo) if p.id == proposal_id), None)
            if found is None:
                return req._send(404, b"no such proposal", "text/plain")
            if action == "approve":
                if found.status == "parked-low-value":
                    raise ValueError(
                        "proposals: promote before approving a parked-low-value proposal"
                    )
                task_id = approve_proposal(found)
                proposals.mark(
                    repo, proposal_id, status="approved",
                    task_id=task_id, approved_by="manual", updated=ctx.now_fn(),
                )
            elif action == "promote":
                proposals.mark(
                    repo, proposal_id, status="open",
                    promote_reason=reason, updated=ctx.now_fn(),
                )
            else:
                proposals.mark(
                    repo, proposal_id, status="denied",
                    deny_reason=reason, updated=ctx.now_fn(),
                )
                if (found.source == "propagation"
                        and (found.promote_reason or "").startswith("pattern:")):
                    pkey = found.promote_reason.split(":", 1)[1]
                    try:
                        patterns.deny(
                            pkey, repo, reason,
                            total_siblings=max(1, len(reg.names()) - 1),
                        )
                    except ValueError:
                        pass
    except ValueError as exc:
        return req._send(400, str(exc).encode("utf-8"), "text/plain")
    if action == "approve":
        return req._json(202, {"task": task_id})
    return req._json(200, {"ok": True})


def _post_critique_answer(req, ctx: AppContext, match):
    return _answer_live_record(
        req, ctx, match.group(1), critique.CRITIQUE_DIR, _srv()._critique_for_live, critique
    )


def _post_probe_answer(req, ctx: AppContext, match):
    return _answer_live_record(
        req, ctx, match.group(1), probe.PROBES_DIR, _srv()._probe_for_live, probe
    )


GET_EXACT = {
    "/api/auto-answers": _get_auto_answers,
    "/api/probes": _get_probes,
    "/api/proposals": _get_proposals,
}
GET_PATTERNS = (
    (_CRITIQUE_LIVE_RE, _get_critique_live),
    (_PROBE_LIVE_RE, _get_probe_live),
)

POST_EXACT = {
    "/api/proposals/sync": _post_proposals_sync,
    "/api/probes/start": _post_probes_start,
    "/api/critiques/start": _post_critiques_start,
}
POST_PATTERNS = (
    (_PROPOSAL_ACTION_RE, _post_proposal_action),
    (_CRITIQUE_ANSWER_RE, _post_critique_answer),
    (_PROBE_ANSWER_RE, _post_probe_answer),
)


def handle_get(req, ctx: AppContext, path: str) -> bool:
    return dispatch_route(req, ctx, path, GET_EXACT, GET_PATTERNS)


def handle_post(req, ctx: AppContext, path: str) -> bool:
    return dispatch_route(req, ctx, path, POST_EXACT, POST_PATTERNS)
