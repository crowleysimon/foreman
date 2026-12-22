"""Queue, plan, repair and landing routes."""
from __future__ import annotations

import dataclasses
import re
import threading
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import batch as batch_mod
import dispatch
import fieldnotes
import landing
import patterns
import plans
import proposals
import registry
import repair
import summaries
from appcontext import AppContext, dispatch_route, safe_child_path
from decisions import DecisionStore
from fixqueue import sync_repo
from reviewfindings import findings_from_confirmations
from runner import Refusal
from sweepbridge import Evidence, Finding, advance, load_queue

_SAFE = re.compile(r"^[A-Za-z0-9._-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{4,40}$")
_REPO_LAND_RE = re.compile(r"^/api/repos/([^/]+)/land$")
_REPO_REPAIR_RE = re.compile(r"^/api/repos/([^/]+)/repair$")
_REPO_REVERT_RE = re.compile(r"^/api/repos/([^/]+)/revert$")
_REPO_DISCARD_BRANCH_RE = re.compile(r"^/api/repos/([^/]+)/discard-branch$")
_REPO_DIFF_RE = re.compile(r"^/api/repos/([^/]+)/diff$")
_REPO_SUMMARY_RE = re.compile(r"^/api/repos/([^/]+)/summary$")
_LANDING_UNDO_RE = re.compile(r"^/api/landings/([A-Za-z0-9._-]+)/undo$")
_LANDING_PROPAGATE_RE = re.compile(r"^/api/landings/([A-Za-z0-9._-]+)/propagate$")
_PATTERN_RETIRE_RE = re.compile(r"^/api/patterns/([A-Za-z0-9._-]+)/retire$")
_PATTERN_REPROPOSE_RE = re.compile(
    r"^/api/patterns/([A-Za-z0-9._-]+)/repropose/([A-Za-z0-9._-]+)$"
)
_REPAIR_LIVE_RE = re.compile(r"^/api/repairs/([A-Za-z0-9._-]+)/live$")
_REPAIR_ANSWER_RE = re.compile(r"^/api/repairs/([A-Za-z0-9._-]+)/answer$")


def _srv():
    import server
    return server


def _get_queue_brief(req, ctx: AppContext):
    raw_query = urlparse(req.path).query
    task_id = raw_query[len("task="):] if raw_query.startswith("task=") else ""
    task_id = unquote(task_id)
    for repo in ctx.registry_fn().names():
        for t in load_queue(repo):
            if t.id == task_id:
                from dispatch import brief_for
                return req._send(
                    200,
                    brief_for(t, ctx.app_root(repo)).encode("utf-8"),
                    "text/plain; charset=utf-8",
                )
    return req._send(404, b"no such task", "text/plain")


def _get_queue(req, ctx: AppContext):
    srv = _srv()
    rows: list[dict] = []
    for repo in ctx.registry_fn().names():
        rows.extend(srv._queue_rows(repo, ctx=ctx))
    return req._json(200, rows)


def _get_plans(req, ctx: AppContext):
    srv = _srv()
    try:
        scan = srv._plans_scan(ctx=ctx)
    except (OSError, ValueError) as exc:
        return req._send(500, str(exc).encode("utf-8"), "text/plain")
    qs = parse_qs(urlparse(req.path).query)
    repo = qs.get("repo", [None])[0]
    if repo is not None:
        if repo not in scan:
            return req._send(400, b"unknown repo", "text/plain")
        links = srv._plan_links(repo)
        return req._json(200, {repo: [srv._plan_item_dict(i, links) for i in scan[repo]]})
    out = {}
    for name, items in scan.items():
        links = srv._plan_links(name)
        out[name] = [srv._plan_item_dict(i, links) for i in items]
    return req._json(200, out)


def _get_file(req, ctx: AppContext):
    qs = parse_qs(urlparse(req.path).query)
    repo = qs.get("repo", [""])[0]
    rel = qs.get("path", [""])[0]
    roots = _srv()._plans_roots(ctx=ctx)
    if repo not in roots:
        return req._send(400, b"unknown repo", "text/plain")
    if not rel or Path(rel).is_absolute() or "\\" in rel:
        return req._send(400, b"a relative file path is required", "text/plain")
    root = roots[repo].resolve()
    try:
        candidate = (root / rel).resolve()
        candidate.relative_to(root)
    except (OSError, ValueError):
        return req._send(400, b"path escapes the repo", "text/plain")
    if candidate.suffix.lower() not in (".md", ".markdown", ".txt"):
        return req._send(400, b"only markdown and text files are readable", "text/plain")
    if not candidate.is_file():
        return req._send(404, b"no such file", "text/plain")
    try:
        if candidate.stat().st_size > 1_000_000:
            return req._send(413, b"file is too large", "text/plain")
        text = candidate.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return req._send(500, str(exc).encode("utf-8"), "text/plain")
    return req._json(200, {
        "repo": repo,
        "path": str(candidate.relative_to(root)),
        "content": text,
    })


def _get_pending(req, ctx: AppContext):
    return req._json(200, _srv()._pending_payload(ctx=ctx, orch=req.orch))


def _get_field_notes(req, ctx: AppContext):
    try:
        unsynced, synced = fieldnotes.partition_notes()
    except (OSError, ValueError) as exc:
        return req._send(500, str(exc).encode("utf-8"), "text/plain")
    return req._json(200, {
        "unsynced": [dataclasses.asdict(n) for n in unsynced],
        "synced": [dataclasses.asdict(n) for n in synced],
        "attention": [dataclasses.asdict(l) for l in _srv()._landing_attention_items(ctx=ctx)],
    })


def _get_landings(req, _ctx: AppContext):
    out = []
    for lid in landing.list_landings():
        try:
            out.append(dataclasses.asdict(landing.load(lid)))
        except ValueError:
            continue
    out.sort(key=lambda r: (r.get("started") or "", r.get("id") or ""), reverse=True)
    return req._json(200, {"landings": out})


def _get_repo_diff(req, ctx: AppContext, match):
    repo = match.group(1)
    if not _SAFE.match(repo) or repo not in ctx.registry_fn().names():
        return req._send(404, b"no such repo", "text/plain")
    body = _srv()._repo_diff_text(repo, ctx=ctx)
    if body is None:
        return req._send(404, b"no base branch", "text/plain")
    return req._send(200, body[:200_000].encode("utf-8"), "text/plain; charset=utf-8")


def _get_repo_summary(req, ctx: AppContext, match):
    srv = _srv()
    repo = match.group(1)
    if not _SAFE.match(repo) or repo not in ctx.registry_fn().names():
        return req._send(404, b"no such repo", "text/plain")
    try:
        record, text = srv._summary_record(repo, ctx=ctx)
    except ValueError as exc:
        return req._send(400, str(exc).encode("utf-8"), "text/plain")
    if record is None:
        if not srv._has_commits(text):
            return req._send(404, b"nothing to summarise", "text/plain")
        return req._send(404, b"no summary yet", "text/plain")
    return req._json(200, dataclasses.asdict(record))


def _get_patterns(req, _ctx: AppContext):
    pats, _bad = patterns.load_all()
    return req._json(200, {"patterns": [dataclasses.asdict(p) for p in pats]})


def _get_repair_live(req, ctx: AppContext, match):
    srv = _srv()
    rid = match.group(1)
    if (not _SAFE.match(rid)
            or safe_child_path(repair.REPAIR_DIR, f"{rid}.json") is None):
        return req._send(400, b"bad path", "text/plain")
    r, refusal = srv._repair_for_live(rid)
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    payload, refusal = srv._live_payload(r.session_id, r.status, ctx=ctx)
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    return req._json(200, payload)


def _post_queue_prove(req, ctx: AppContext):
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    repo = str(payload.get("repo", ""))
    task_id = str(payload.get("task", ""))
    reg = ctx.registry_fn()
    if repo not in reg.names():
        return req._send(400, b"unknown repo", "text/plain")
    if not any(t.id == task_id for t in load_queue(repo)):
        return req._send(400, b"unknown task", "text/plain")
    root = reg.path(repo)
    if not root.is_dir():
        return req._send(400, b"no such repo on disk", "text/plain")
    with ctx.dispatch_lock:
        if repo in req.orch.busy_repos():
            return req._send(409, f"{repo}: a batch is already active".encode(), "text/plain")

        def job(_c):
            try:
                return dispatch.prove_and_record(repo, task_id, root, run=ctx.prove_run_fn)
            finally:
                with ctx.dispatch_lock:
                    ctx.hand_prove_waiting.discard(repo)

        ctx.hand_prove_waiting.add(repo)
        req.orch.enqueue(("prove", repo, task_id), job)
    return req._json(202, {"task": task_id})


def _post_queue_sync(req, ctx: AppContext):
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    repo = str(payload.get("repo", ""))
    if repo not in ctx.registry_fn().names():
        return req._send(400, b"unknown repo", "text/plain")
    confirms = []
    for rid in ctx.run_ids():
        confirms.extend(d for d in DecisionStore(rid).all() if d.app == repo)
    review_findings, _links = findings_from_confirmations(repo, confirms)
    sync_repo(repo, review_findings)
    return req._json(200, _srv()._queue_rows(repo, ctx=ctx))


def _post_plans_dispatch(req, ctx: AppContext):
    srv = _srv()
    ensure_service = ctx.ensure_service_fn or srv.ensure_service
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    repo = str(payload.get("repo", ""))
    item_id = str(payload.get("item_id", ""))
    reg = ctx.registry_fn()
    roots = srv._plans_roots(ctx=ctx)
    if repo not in roots:
        return req._send(400, b"unknown repo", "text/plain")
    if repo not in reg.names():
        return req._send(400, b"read-only app items are not dispatchable", "text/plain")
    root = roots[repo]
    try:
        items = plans.scan(root, repo)
    except (OSError, ValueError) as exc:
        return req._send(500, str(exc).encode("utf-8"), "text/plain")
    target = next((i for i in items if i.id == item_id), None)
    if target is None:
        return req._send(404, b"no such plan item", "text/plain")
    if not target.dispatchable:
        return req._send(400, b"item is not dispatchable", "text/plain")
    if target.done:
        return req._send(400, b"item is already done", "text/plain")
    if not (root / "gradlew").is_file():
        return req._send(400, b"no gradlew for this app", "text/plain")
    if not ensure_service():
        return req._send(503, b"OpenCode service unavailable", "text/plain")
    with ctx.dispatch_lock:
        if repo in req.orch.busy_repos():
            return req._send(409, f"{repo}: a batch is already active".encode(), "text/plain")
        existing = next(
            (t for t in load_queue(repo) if t.finding_id == target.id or t.id == target.id),
            None,
        )
        if existing is not None and existing.status in ("done", "rejected"):
            return req._send(
                409, f"cannot re-run terminal plan task ({existing.status})".encode(), "text/plain"
            )
        if existing is not None and existing.status != "pending":
            advance(repo, existing.id, "pending", attempts=0)
        finding = Finding(
            id=target.id, repo=repo, rule_id=dispatch.PLAN_TASK_RULE,
            section="plan", severity="S3", summary=target.title,
            evidence=(Evidence("plan_file", target.source_path, target.detail),),
            detail=target.detail,
        )
        sync_repo(repo, [finding])
        tasks = load_queue(repo)
        task_id = next((t.id for t in tasks if t.finding_id == target.id), None)
        if task_id is None:
            return req._send(500, b"failed to queue plan task", "text/plain")
        pending = [task_id]
        b = batch_mod.new_batch(repo, pending, ctx.now_fn(), origin="manual")
        batch_mod.save(b)
    return req._json(202, {
        "batch": b.id, "tasks": len(pending),
        "task_id": task_id,
        "waiting": req.orch.session_count() >= reg.max_concurrent,
    })


def _post_plans_triage(req, ctx: AppContext):
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    repo = str(payload.get("repo", ""))
    item_id = str(payload.get("item_id", ""))
    reg = ctx.registry_fn()
    roots = _srv()._plans_roots(ctx=ctx)
    if repo not in roots:
        return req._send(400, b"unknown repo", "text/plain")
    if repo not in reg.names():
        return req._send(400, b"read-only app items are not triageable", "text/plain")
    try:
        items = plans.scan(roots[repo], repo)
    except (OSError, ValueError) as exc:
        return req._send(500, str(exc).encode("utf-8"), "text/plain")
    target = next((i for i in items if i.id == item_id), None)
    if target is None:
        return req._send(404, b"no such plan item", "text/plain")
    if not target.triageable:
        return req._send(400, b"item is not triageable", "text/plain")
    if target.done:
        return req._send(400, b"item is already done", "text/plain")
    try:
        with ctx.proposals_lock:
            existing = proposals.load(repo)
            prop = next((p for p in existing if p.promote_reason == target.id), None)
            if prop is None:
                pid = proposals.make_id(repo, target.title)
                if any(p.id == pid for p in existing):
                    pid = proposals.make_id(repo, f"{target.title} {target.id}")
                now = ctx.now_fn()
                prop = proposals.Proposal(
                    id=pid, repo=repo, title=target.title,
                    argument=f"{target.detail}\n\nFrom {target.source_path}:{target.line_no}",
                    refs=(), source="handover", priority="S3",
                    status="open", promote_reason=target.id,
                    created=now, updated=now,
                )
                existing.append(prop)
                proposals.save(repo, existing)
    except ValueError as exc:
        return req._send(400, str(exc).encode("utf-8"), "text/plain")
    return req._json(200, {"proposal_id": prop.id, "proposal_status": prop.status})


def _post_plans_checklist(req, ctx: AppContext):
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    repo = str(payload.get("repo", ""))
    item_id = str(payload.get("item_id", ""))
    done = bool(payload.get("done", False))
    roots = _srv()._plans_roots(ctx=ctx)
    if repo not in roots:
        return req._send(400, b"unknown repo", "text/plain")
    root = roots[repo]
    try:
        items = plans.scan(root, repo)
    except (OSError, ValueError) as exc:
        return req._send(500, str(exc).encode("utf-8"), "text/plain")
    if not plans.mark_done(root, item_id, items, done):
        return req._send(404, b"no such plan item", "text/plain")
    return req._json(200, {"ok": True, "done": done})


def _post_plans_refresh(req, ctx: AppContext):
    plans.invalidate_cache()
    try:
        scan = _srv()._plans_scan(ctx=ctx)
    except (OSError, ValueError) as exc:
        return req._send(500, str(exc).encode("utf-8"), "text/plain")
    return req._json(200, {
        "ok": True,
        "repos": len(scan),
        "items": sum(len(v) for v in scan.values()),
    })


def _post_repair_answer(req, ctx: AppContext, match):
    srv = _srv()
    rid = match.group(1)
    if (not _SAFE.match(rid)
            or safe_child_path(repair.REPAIR_DIR, f"{rid}.json") is None):
        return req._send(400, b"bad path", "text/plain")
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    r, refusal = srv._repair_for_live(rid)
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    resp, refusal = srv._answer_payload(r.session_id, payload, ctx=ctx)
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    question = srv._next_question(r.session_id, ctx=ctx)
    try:
        fresh = repair.load(r.id)
    except ValueError:
        return req._json(200, resp)
    repair.replace_and_save(fresh, question=question)
    return req._json(200, resp)


def _post_repo_summary(req, ctx: AppContext, match):
    srv = _srv()
    ensure_service = ctx.ensure_service_fn or srv.ensure_service
    repo = match.group(1)
    reg = ctx.registry_fn()
    if not _SAFE.match(repo) or repo not in reg.names():
        return req._send(404, b"no such repo", "text/plain")
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    force = bool(payload.get("force"))
    with ctx.summary_lock:
        try:
            record, text = srv._summary_record(repo, ctx=ctx)
        except ValueError as exc:
            return req._send(400, str(exc).encode("utf-8"), "text/plain")
        if record is not None and record.status == "ready" and not force:
            return req._json(200, dataclasses.asdict(record))
        if record is not None and record.status == "generating":
            return req._json(202, dataclasses.asdict(record))
        if not srv._has_commits(text):
            return req._send(404, b"nothing to summarise", "text/plain")
        if not ensure_service():
            return req._send(503, b"OpenCode service unavailable", "text/plain")
        commits = landing.pending_commits(ctx.app_root(repo))
        shas, subjects, tasks, gate, source = srv._summary_facts(repo, commits, ctx=ctx)
        provenance = summaries.provenance_for(repo, shas, gate, source)
        model = registry.format_model(reg.model) or "executor"
        generating = summaries.Summary(
            repo=repo, shas=tuple(shas),
            diff_sha256=summaries.diff_sha(text),
            status="generating", text=None, provenance=provenance,
            meta={
                "model": model, "generated_at": None,
                "bytes_sent": len(text[:summaries.MAX_DIFF_CHARS].encode("utf-8")),
                "truncated": len(text) > summaries.MAX_DIFF_CHARS,
            },
            error=None, started_at=ctx.now_fn(),
        )
        summaries.save(generating)
        threading.Thread(
            target=srv._summary_bg,
            args=(repo, text, shas, subjects, tasks, provenance, ctx, req.orch),
            daemon=True,
        ).start()
    return req._json(202, dataclasses.asdict(generating))


def _post_repo_repair(req, ctx: AppContext, match):
    import opencode_client

    srv = _srv()
    ensure_service = ctx.ensure_service_fn or srv.ensure_service
    repo = match.group(1)
    reg = ctx.registry_fn()
    if not _SAFE.match(repo) or repo not in reg.names():
        return req._send(404, b"no such repo", "text/plain")
    if not ensure_service():
        return req._send(503, b"OpenCode service unavailable", "text/plain")
    with ctx.dispatch_lock:
        active = repair.active_for(repo)
        if active is not None or repo in ctx.repair_starting:
            return req._send(409, f"{repo}: a repair is already running".encode(), "text/plain")
        reason = req.orch.action_busy_reason(repo)
        if reason is not None:
            return req._send(409, f"{repo}: {reason}".encode(), "text/plain")
        latest = landing.latest_for(repo)
        if latest is None or not repair.repairable(latest):
            return req._send(409, f"{repo}: no repairable failed landing".encode(), "text/plain")
        ctx.repair_starting.add(repo)
    try:
        p = ctx.app_root(repo)
        try:
            landing.preconditions(repo, p)
        except Refusal as exc:
            return req._send(409, str(exc).encode("utf-8"), "text/plain")
        try:
            r = repair.start(
                repo, p, latest, ctx.client_fn(), reg.model, repair.REPAIR_PERMISSIONS
            )
        except (opencode_client.ServiceError,
                opencode_client.ServiceUnavailable, OSError, ValueError) as exc:
            return req._send(503, f"repair failed to start: {exc}".encode(), "text/plain")
        return req._json(202, {"repair": r.id})
    finally:
        with ctx.dispatch_lock:
            ctx.repair_starting.discard(repo)


def _post_repo_land(req, ctx: AppContext, match):
    srv = _srv()
    ensure_service = ctx.ensure_service_fn or srv.ensure_service
    repo = match.group(1)
    reg = ctx.registry_fn()
    if not _SAFE.match(repo) or repo not in reg.names():
        return req._send(404, b"no such repo", "text/plain")
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    approve_sig = bool(payload.get("approve_significant"))
    retry_auto = bool(payload.get("retry_autoland"))
    p = ctx.app_root(repo)

    if approve_sig or retry_auto:
        entry = reg.apps.get(repo)
        if entry is None or not entry.package:
            return req._send(409, f"{repo}: no package in the registry".encode(), "text/plain")
        if not ensure_service():
            return req._send(503, b"OpenCode service unavailable", "text/plain")
        with ctx.dispatch_lock:
            if repo in ctx.landing or repo in ctx.autoland_waiting:
                return req._send(409, b"a landing is already running", "text/plain")
            reason = req.orch.action_busy_reason(repo)
            if reason is not None:
                return req._send(409, reason.encode(), "text/plain")
            try:
                base, from_branch, _ = landing.preconditions(repo, p)
                active = landing.active_pending_commits(repo, p)
                if not active:
                    raise Refusal(f"{repo}: nothing active to land on {base}")
                work_tip = landing.ref_sha(p, landing.WORK_BRANCH, short=True)
            except Refusal as exc:
                return req._send(409, str(exc).encode("utf-8"), "text/plain")
            lineage = landing.lineage_for(active)
            if retry_auto:
                landing.reset_lineage_repairs(repo, lineage)
            record = req.orch.enqueue_autoland(
                repo, p, base, from_branch, active, work_tip,
                approve_significant_tip=work_tip if approve_sig else "",
            )
        return req._json(202, {"landing": record.id, "mode": "auto"})

    with ctx.dispatch_lock:
        if repo in ctx.landing or repo in ctx.autoland_waiting:
            return req._send(409, b"a landing is already running", "text/plain")
        if repo in req.orch.busy_repos() or req.orch.active_critique(repo):
            return req._send(409, b"a run is active for this repo", "text/plain")
        try:
            base, from_branch, commits = landing.preconditions(repo, p)
        except Refusal as exc:
            return req._send(409, str(exc).encode("utf-8"), "text/plain")
        record = landing.new_record(repo, base, from_branch, landing.ref_sha(p, base), commits)
        ctx.landing.add(repo)
    try:
        threading.Thread(
            target=srv._land_bg, args=(record, ctx, req.orch), daemon=True
        ).start()
    except Exception as exc:  # noqa: BLE001
        with ctx.dispatch_lock:
            ctx.landing.discard(repo)
        try:
            landing.finish(
                record, "failed",
                f"could not start the landing: {type(exc).__name__}: {exc}",
            )
        except OSError:
            pass
        return req._send(503, f"could not start the landing: {exc}".encode("utf-8"), "text/plain")
    return req._json(202, {"landing": record.id})


def _post_repo_discard_branch(req, ctx: AppContext, match):
    repo = match.group(1)
    reg = ctx.registry_fn()
    if not _SAFE.match(repo) or repo not in reg.names():
        return req._send(404, b"no such repo", "text/plain")
    with ctx.dispatch_lock:
        reason = req.orch.action_busy_reason(repo)
        if reason is not None:
            return req._send(409, f"{repo}: {reason}".encode(), "text/plain")
        ctx.landing.add(repo)
    try:
        root = ctx.app_root(repo)
        entry = reg.apps.get(repo)
        pkg = entry.package if entry is not None else ""
        try:
            commits_before = landing.active_pending_commits(repo, root)
            rec, active_shas = landing.discard_branch(repo, root, release_pkg=pkg)
        except Refusal as exc:
            return req._send(409, str(exc).encode("utf-8"), "text/plain")
        for tid in req.orch.tasks_for_shas(repo, active_shas, commits=commits_before):
            advance(repo, tid, "rejected")
        ctx.invalidate_pending_cache()
        return req._json(200, {
            "landing": dataclasses.asdict(rec),
            "discarded_commits": list(active_shas),
        })
    finally:
        with ctx.dispatch_lock:
            ctx.landing.discard(repo)


def _post_landing_undo(req, ctx: AppContext, match):
    lid = match.group(1)
    if (not _SAFE.match(lid)
            or safe_child_path(landing.LANDINGS_DIR, f"{lid}.json") is None):
        return req._send(400, b"bad path", "text/plain")
    try:
        target = landing.load(lid)
    except ValueError:
        return req._send(404, b"no such landing", "text/plain")
    repo = target.repo
    reg = ctx.registry_fn()
    if repo not in reg.names():
        return req._send(404, b"no such repo", "text/plain")
    with ctx.dispatch_lock:
        reason = req.orch.action_busy_reason(repo)
        if reason is not None:
            return req._send(409, f"{repo}: {reason}".encode(), "text/plain")
        ctx.landing.add(repo)
    try:
        entry = reg.apps.get(repo)
        pkg = entry.package if entry is not None else ""
        try:
            updated = landing.undo_landing(
                lid, ctx.app_root(repo), ctx.prove_run_fn, release_pkg=pkg
            )
        except Refusal as exc:
            return req._send(409, str(exc).encode("utf-8"), "text/plain")
        shas = [
            str(c.get("sha", ""))
            for c in updated.commits
            if isinstance(c, dict) and c.get("sha")
        ]
        for tid in req.orch.tasks_for_shas(repo, shas, commits=updated.commits):
            advance(repo, tid, "blocked")
        return req._json(200, {"landing": dataclasses.asdict(updated)})
    finally:
        with ctx.dispatch_lock:
            ctx.landing.discard(repo)


def _post_landing_propagate(req, ctx: AppContext, match):
    lid = match.group(1)
    if (not _SAFE.match(lid)
            or safe_child_path(landing.LANDINGS_DIR, f"{lid}.json") is None):
        return req._send(400, b"bad path", "text/plain")
    try:
        target = landing.load(lid)
    except ValueError:
        return req._send(404, b"no such landing", "text/plain")
    if target.status != "passed":
        return req._send(
            409, f"landing {lid} is {target.status}, not passed".encode("utf-8"),
            "text/plain",
        )
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    clause = str(payload.get("contract_clause") or "").strip()
    title = str(payload.get("title") or "").strip()
    if not title:
        first_subj = ""
        for c in target.commits or ():
            if isinstance(c, dict) and c.get("subject"):
                first_subj = str(c["subject"]).strip()
                break
        title = first_subj or f"Apply {clause or target.id} pattern"
    why = str(payload.get("why") or target.note or title).strip()
    change = str(payload.get("suggested_change") or title).strip()
    key = patterns.derive_key(clause, title)
    pat = patterns.get_or_create(patterns.Pattern(
        key=key,
        title=title,
        why=why,
        suggested_change=change,
        contract_clause=clause,
        source_app=target.repo,
        source_commit=target.post or target.work_tip or "",
        first_seen=ctx.now_fn(),
    ))
    with ctx.proposals_lock:
        created = patterns.propagate(pat, ctx.registry_fn().names())
    return req._json(200, {"pattern": dataclasses.asdict(pat), "created": created})


def _post_pattern_retire(req, _ctx: AppContext, match):
    key = match.group(1)
    if (not _SAFE.match(key)
            or safe_child_path(patterns.PATTERNS_DIR, f"{key}.json") is None):
        return req._send(400, b"bad path", "text/plain")
    try:
        pat = patterns.retire(key)
    except ValueError:
        return req._send(404, b"no such pattern", "text/plain")
    return req._json(200, {"pattern": dataclasses.asdict(pat)})


def _post_pattern_repropose(req, ctx: AppContext, match):
    key, app = match.groups()
    if (not _SAFE.match(key)
            or safe_child_path(patterns.PATTERNS_DIR, f"{key}.json") is None):
        return req._send(400, b"bad path", "text/plain")
    if app in ("", ".", "..") or not _SAFE.match(app) or app not in ctx.registry_fn().names():
        return req._send(400, b"unknown repo", "text/plain")
    try:
        pat = patterns.clear_denial(key, app)
    except ValueError:
        return req._send(404, b"no such pattern", "text/plain")
    with ctx.proposals_lock:
        created = patterns.propagate(pat, [app], reopen=True)
    return req._json(200, {"pattern": dataclasses.asdict(pat), "created": created})


def _post_field_notes_sync(req, ctx: AppContext):
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    reg = ctx.registry_fn()
    if payload.get("all"):
        wm = fieldnotes.mark_synced(all_repos=True, repos=reg.names())
        return req._json(200, {"ok": True, "watermarks": wm})
    repo = str(payload.get("repo", "")).strip()
    if not repo or repo not in reg.names():
        return req._send(400, b"unknown repo", "text/plain")
    wm = fieldnotes.mark_synced(repo=repo)
    return req._json(200, {"ok": True, "watermarks": wm})


def _post_repo_revert(req, ctx: AppContext, match):
    repo = match.group(1)
    if not _SAFE.match(repo) or repo not in ctx.registry_fn().names():
        return req._send(404, b"no such repo", "text/plain")
    payload, refusal = req._json_body()
    if refusal is not None:
        return req._send(*refusal, "text/plain")
    sha = str(payload.get("sha", "")).strip()
    if not _SHA_RE.match(sha):
        return req._send(400, b"blank or malformed sha", "text/plain")
    with ctx.dispatch_lock:
        if repo in req.orch.busy_repos():
            return req._send(409, f"{repo}: a run is active for this repo".encode(), "text/plain")
        try:
            rec = landing.revert_commit(repo, ctx.app_root(repo), sha)
        except Refusal as exc:
            return req._send(409, str(exc).encode("utf-8"), "text/plain")
        if rec.status != "reverted":
            return req._send(409, rec.note.encode("utf-8"), "text/plain")
        task_id = ctx.batch_index.task_for_sha(repo, sha)
        if task_id:
            advance(repo, task_id, "rejected")
    return req._json(200, {"revert": dataclasses.asdict(rec)})


GET_EXACT = {
    "/api/queue/brief": _get_queue_brief,
    "/api/queue": _get_queue,
    "/api/plans": _get_plans,
    "/api/file": _get_file,
    "/api/pending": _get_pending,
    "/api/field-notes": _get_field_notes,
    "/api/landings": _get_landings,
    "/api/patterns": _get_patterns,
}
GET_PATTERNS = (
    (_REPO_DIFF_RE, _get_repo_diff),
    (_REPO_SUMMARY_RE, _get_repo_summary),
    (_REPAIR_LIVE_RE, _get_repair_live),
)

POST_EXACT = {
    "/api/queue/prove": _post_queue_prove,
    "/api/queue/sync": _post_queue_sync,
    "/api/plans/dispatch": _post_plans_dispatch,
    "/api/plans/triage": _post_plans_triage,
    "/api/plans/checklist": _post_plans_checklist,
    "/api/plans/refresh": _post_plans_refresh,
    "/api/field-notes/sync": _post_field_notes_sync,
}
POST_PATTERNS = (
    (_REPAIR_ANSWER_RE, _post_repair_answer),
    (_REPO_SUMMARY_RE, _post_repo_summary),
    (_REPO_REPAIR_RE, _post_repo_repair),
    (_REPO_LAND_RE, _post_repo_land),
    (_REPO_DISCARD_BRANCH_RE, _post_repo_discard_branch),
    (_LANDING_UNDO_RE, _post_landing_undo),
    (_LANDING_PROPAGATE_RE, _post_landing_propagate),
    (_PATTERN_RETIRE_RE, _post_pattern_retire),
    (_PATTERN_REPROPOSE_RE, _post_pattern_repropose),
    (_REPO_REVERT_RE, _post_repo_revert),
)


def handle_get(req, ctx: AppContext, path: str) -> bool:
    return dispatch_route(req, ctx, path, GET_EXACT, GET_PATTERNS)


def handle_post(req, ctx: AppContext, path: str) -> bool:
    return dispatch_route(req, ctx, path, POST_EXACT, POST_PATTERNS)
