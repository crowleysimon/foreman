"""Drive one session per repo through its lifecycle, then prove its fix.

The runner's red-green and the gate's two invocations run unchanged; this
module decides WHEN a session is ready to be proven and what to do with the
result: land `done`, reject an already-fixed defect, or feed a failed proof
back into the same session for another attempt.
"""
from __future__ import annotations

import dataclasses
import subprocess
import threading
from dataclasses import replace
from pathlib import Path
from typing import Callable

import appstate
import batch as batch_mod
from batch import Entry
from gate import run_gate
from opencode_client import (ServiceError, ServiceUnavailable, idle_state,
                            session_alive)
from proposals import PROPOSAL_RULE
import usage

PLAN_TASK_RULE = "plan-task"
from proof import verify
from runner import (AlreadyFixed, GIT_TIMEOUT_S, NAMED_TEST_FILE, Refusal,
                    WORK_BRANCH, check_preconditions, ensure_worktree,
                    format_commit_message, is_linked_worktree, prove_from_tree,
                    worktree_path)
from sweepbridge import load_queue

MAX_ATTEMPTS = 3

# start_entry and abort_entry both do load-modify-save on the same record, and
# prove-stage writes arrive while a Gradle run holds the repo lock. Without
# one lock, an abort between a starter's load and its save would be silently
# overwritten. This is never held across Gradle; CAS writes take it briefly.
_BATCH_LOCK = threading.Lock()

# A sentinel: proves never clear a batch's gate, so "no gate update" must be
# distinguishable from "write None".
_UNSET = object()

_BRIEF = """You are fixing one defect in the {repo} Android app.

The repository root is: {repo_root}
Work only inside it. Do not edit anything outside it.

Task: {task_id}
Defect: {summary}

Evidence:
{evidence}

Rules, all binding:
* If a decision is genuinely the human's, ask it with the `question` tool. The
  task parks until they answer and other work keeps running. Do not guess when
  the decision is theirs, and do not ask permission for work the task already
  gives you.
* Make the smallest change that fixes the defect.
* Write or repair the covering test. It must FAIL without your change and PASS
  with it. A test that passes either way is not a fix.
* No @Ignore, no lint baseline edits, no weakening an assertion to make it pass.
* Touch only the files the fix needs.
* Do NOT commit. Leave the change in the working tree.
* If the defect is ALREADY FIXED in the code, make NO change at all and put
  `ALREADY FIXED` on the first line of `.foreman-test`. Do not invent work.
* Otherwise write the fully-qualified name of the covering test -- the one
  that fails without your fix -- on the first line of `.foreman-test` in the
  repo root. The runner reverts your production change and runs exactly that
  test to prove it fails without the fix.
* When you are done, stop. Do not run Gradle; the runner proves the change.
"""


_PROPOSAL_BRIEF = """You are implementing one improvement in the {repo} Android app.

The repository root is: {repo_root}
Work only inside it. Do not edit anything outside it.

Improvement: {title}
Why it matters: {argument}

References:
{refs}

Rules, all binding:
* If a decision is genuinely the human's, ask it with the `question` tool. The
  task parks until they answer and other work keeps running.
* Make the smallest change that implements the improvement.
* Write a covering test. It must FAIL without your change and PASS with it.
  If this improvement cannot be proven by a test, say so instead of inventing
  a vacuous one; a test that passes either way is not an improvement.
* No @Ignore, no lint baseline edits, no weakening an assertion to make it pass.
* Touch only the files the improvement needs.
* Do NOT commit. Leave the change in the working tree.
* Write the fully-qualified name of the covering test on the first line of
  `.foreman-test` in the repo root. The runner reverts your production change
  and runs exactly that test to prove it fails without the fix.
* When you are done, stop. Do not run Gradle; the runner proves the change.
"""


_PLAN_TASK_BRIEF = '''You are implementing one task from a superpowers plan in the {repo} Android app.

The repository root is: {repo_root}
Work only inside it. Do not edit anything outside it.

Task: {task_id}
{title}

Plan file: {plan_file}
Context from the plan:
{context}

Rules, all binding:
* If a decision is genuinely the human's, ask it with the `question` tool. The
  task parks until they answer and other work keeps running. Do not guess when
  the decision is theirs.
* Make the smallest change that implements the task.
* Write a covering test where one is meaningful. Write the fully-qualified name
  of the covering test on the first line of `.foreman-test` in the repo root.
  If no single test can cover this task, leave `.foreman-test` absent -- the
  landing gate still runs the full suite.
* No @Ignore, no lint baseline edits, no weakening an assertion to make it pass.
* Touch only the files the task needs.
* Do NOT commit. Leave the change in the working tree.
* When you are done, stop. Do not run Gradle; the runner proves the change.
'''


def brief_for(task, repo_root: Path) -> str:
    """The instruction handed to the agent. The rules are the family's own."""
    if getattr(task, "rule_id", "") == PROPOSAL_RULE:
        refs = "\n".join(f"  - {e[1]}: {e[2]}" for e in task.evidence) or "  (none)"
        return _PROPOSAL_BRIEF.format(repo=task.repo, task_id=task.id,
                                      repo_root=str(repo_root),
                                      title=task.summary,
                                      argument=next((e[2] for e in task.evidence
                                                     if e[0] == "argument"), ""),
                                      refs=refs)
    if getattr(task, "rule_id", "") == PLAN_TASK_RULE:
        ev = list(task.evidence or [])
        plan_file = ev[0][1] if ev else "(unknown)"
        context = ev[0][2] if ev else "(none)"
        return _PLAN_TASK_BRIEF.format(repo=task.repo, task_id=task.id,
                                       repo_root=str(repo_root),
                                       title=task.summary,
                                       plan_file=plan_file, context=context)
    ev = "\n".join(f"  - {e[1]}: {e[2]}" for e in task.evidence) or "  (none recorded)"
    return _BRIEF.format(repo=task.repo, task_id=task.id,
                         summary=task.summary, evidence=ev,
                         repo_root=str(repo_root))


# From the spike: this exact ruleset was accepted by the service; the
# environment already pre-allows shell, so it is belt-and-braces. The
# wildcard action was NOT measured, which is why this uses the measured
# `shell` rule. Permission-request parks are implemented but unverified
# against the real service -- no request ever appeared to measure.
PERMISSIONS = [appstate.development_permission(),
               {"action": "shell", "resource": "*", "effect": "allow"}]


def _entry(b: batch_mod.Batch, task_id: str) -> batch_mod.Entry:
    try:
        return next(e for e in b.entries if e.task_id == task_id)
    except StopIteration:
        raise ValueError(f"{b.id}: no entry {task_id!r}") from None


def _set(b: batch_mod.Batch, task_id: str, **fields) -> batch_mod.Batch:
    entries = tuple(replace(e, **fields) if e.task_id == task_id else e
                    for e in b.entries)
    out = replace(b, entries=entries)
    batch_mod.save(out)
    return out


def _set_if(batch_id: str, task_id: str, expected: str, gate=_UNSET,
            **fields) -> batch_mod.Batch | None:
    """Compare-and-set one entry, re-loading the batch first.

    Returns None when the entry is no longer in `expected` -- a proof that
    finished after a hand abort must not resurrect the run. `gate` (when
    given) updates the batch-level gate in the same write.
    """
    with _BATCH_LOCK:
        b = batch_mod.load(batch_id)
        e = _entry(b, task_id)
        if e.status != expected:
            return None
        entries = tuple(replace(x, **fields) if x.task_id == task_id else x
                        for x in b.entries)
        out = replace(b, entries=entries)
        if gate is not _UNSET:
            out = replace(out, gate=gate)
        batch_mod.save(out)
        return out


def _set_gate(batch_id: str, task_id: str, gate) -> batch_mod.Batch | None:
    """Record the gate on the batch, pass or fail; the latest attempt wins.

    A CAS write like the other prove-stage writes: an aborted run must not
    leave a fresh gate behind either.
    """
    return _set_if(batch_id, task_id, "proving", gate={
        "passed": gate.passed, "reason": gate.reason,
        "runs": [dataclasses.asdict(r) for r in gate.runs]})


def fail_entry(batch_id: str, task_id: str, note: str) -> batch_mod.Batch:
    """Mark a queued/starting entry failed by name, under the batch lock.

    `_start_next` uses this for a stale record -- one naming an app or task
    that no longer exists. Left queued it would hold the repo's dispatch
    guard forever.
    """
    with _BATCH_LOCK:
        b = batch_mod.load(batch_id)
        e = _entry(b, task_id)
        if e.status not in ("queued", "starting"):
            return b
        return _set(b, task_id, status="failed", note=note[:300],
                    question=None)


def _interrupt_best_effort(client, sid: str) -> None:
    if not sid:
        return
    try:
        client.interrupt(sid)
    except (ServiceError, ServiceUnavailable):
        pass


def start_entry(batch_id: str, task_id: str, client, repo_path: Path,
                model: dict | None = None, *,
                model_tier: str = "",
                free_pool: tuple[dict, ...] = (),
                paid_fallback: dict | None = None) -> batch_mod.Batch:
    """Start one queued entry. Serialized with abort_entry via claim + CAS.

    Claims `"starting"` briefly under `_BATCH_LOCK`, releases the lock while
    checking preconditions and calling OpenCode HTTP APIs, and finalizes via
    CAS against `"starting"`. If an abort lands mid-start, the abort stands
    and any newly created session is interrupted best-effort.
    """
    import model_pool
    import registry as registry_mod

    with _BATCH_LOCK:
        b = batch_mod.load(batch_id)
        e = _entry(b, task_id)
        if e.status == "queued":
            task = _task(b.repo, task_id)
            b = _set(b, task_id, status="starting")
        elif e.status == "starting" and e.session_id:
            task = _task(b.repo, task_id)
        else:
            return b                       # aborted, moved on, or already claimed

    repo = b.repo
    sid = e.session_id
    created_sid = ""
    try:
        try:
            wt = ensure_worktree(repo, Path(repo_path))
            check_preconditions(repo, wt)
        except Refusal as exc:
            out = _set_if(batch_id, task_id, "starting", status="failed",
                          note=str(exc)[:300])
            if out is not None:
                _bump_start_attempts(repo, task_id)
                return out
            return _current(batch_id)

        active_model = model
        active_tier = model_tier
        tried_free: set[str] = set(getattr(e, "tried_free", ()) or ())
        failovers = int(getattr(e, "failover_count", 0) or 0)

        while True:
            model_label = (registry_mod.format_model(active_model)
                           if isinstance(active_model, dict) else str(active_model or ""))
            if not sid:
                try:
                    sid = client.create_session(wt,
                                                f"foreman: {repo} {task_id}",
                                                model=active_model, permissions=PERMISSIONS)
                except ServiceUnavailable:
                    out = _set_if(batch_id, task_id, "starting", status="queued")
                    return out if out is not None else _current(batch_id)
                except ServiceError as exc:
                    kind = model_pool.classify_error(str(exc))
                    if active_tier == "free" and model_pool.is_failover_error(kind):
                        model_pool.record_failure(active_model, str(exc), kind=kind)
                        if model_label:
                            tried_free.add(model_label)
                        failovers += 1
                        nxt = (model_pool.pick_free(free_pool, exclude=tried_free)
                               if failovers < model_pool.MAX_FREE_FAILOVERS else None)
                        if nxt is not None:
                            if _set_if(batch_id, task_id, "starting",
                                       tried_free=tuple(sorted(tried_free)),
                                       failover_count=failovers,
                                       last_error_kind=kind) is None:
                                return _current(batch_id)
                            active_model = nxt
                            continue
                        if paid_fallback is not None:
                            if _set_if(batch_id, task_id, "starting",
                                       tried_free=tuple(sorted(tried_free)),
                                       failover_count=failovers,
                                       last_error_kind=kind) is None:
                                return _current(batch_id)
                            active_model = paid_fallback
                            active_tier = "paid"
                            continue
                        out = _set_if(
                            batch_id, task_id, "starting", status="queued",
                            session_id="", question=None,
                            tried_free=tuple(sorted(tried_free)),
                            failover_count=failovers,
                            last_error_kind=kind,
                            note=f"waiting for free model or paid quota ({kind})"[:300],
                        )
                        return out if out is not None else _current(batch_id)
                    out = _set_if(batch_id, task_id, "starting", status="failed",
                                  note=f"no session: {exc}"[:300],
                                  model=model_label, model_tier=active_tier)
                    if out is not None:
                        _bump_start_attempts(repo, task_id)
                        return out
                    return _current(batch_id)
                created_sid = sid
                out = _set_if(batch_id, task_id, "starting", session_id=sid,
                              status="starting", model=model_label,
                              model_tier=active_tier,
                              tried_free=tuple(sorted(tried_free)),
                              failover_count=failovers)
                if out is None:
                    _interrupt_best_effort(client, sid)
                    return _current(batch_id)
                b = out
            # Prompt only if the brief is not already in the session: a crash
            # between create and save, or between prompt and save, must not
            # double-brief.
            try:
                msgs = client.messages(sid)
                if not any(m.get("type") == "user" for m in msgs):
                    client.prompt(sid, brief_for(task, wt))
            except ServiceUnavailable:
                out = _set_if(batch_id, task_id, "starting", status="starting")
                return out if out is not None else _current(batch_id)
            except ServiceError as exc:
                kind = model_pool.classify_error(str(exc))
                if active_tier == "free" and model_pool.is_failover_error(kind):
                    model_pool.record_failure(active_model, str(exc), kind=kind)
                    if model_label:
                        tried_free.add(model_label)
                    failovers += 1
                    nxt = (model_pool.pick_free(free_pool, exclude=tried_free)
                           if failovers < model_pool.MAX_FREE_FAILOVERS else None)
                    if nxt is not None:
                        if _set_if(batch_id, task_id, "starting", session_id="",
                                   tried_free=tuple(sorted(tried_free)),
                                   failover_count=failovers,
                                   last_error_kind=kind) is None:
                            return _current(batch_id)
                        active_model = nxt
                        sid = ""
                        created_sid = ""
                        continue
                    if paid_fallback is not None:
                        if _set_if(batch_id, task_id, "starting", session_id="",
                                   tried_free=tuple(sorted(tried_free)),
                                   failover_count=failovers,
                                   last_error_kind=kind) is None:
                            return _current(batch_id)
                        active_model = paid_fallback
                        active_tier = "paid"
                        sid = ""
                        created_sid = ""
                        continue
                    out = _set_if(
                        batch_id, task_id, "starting", status="queued",
                        session_id="", question=None,
                        tried_free=tuple(sorted(tried_free)),
                        failover_count=failovers,
                        last_error_kind=kind,
                        note=f"waiting for free model or paid quota ({kind})"[:300],
                    )
                    return out if out is not None else _current(batch_id)
                out = _set_if(batch_id, task_id, "starting", status="failed",
                              note=f"no prompt: {exc}"[:300])
                if out is not None:
                    _bump_start_attempts(repo, task_id)
                    return out
                return _current(batch_id)
            break
        out = _set_if(batch_id, task_id, "starting", status="running", question=None,
                      model=model_label or e.model,
                      model_tier=active_tier or e.model_tier,
                      tried_free=tuple(sorted(tried_free)),
                      failover_count=failovers)
        if out is None:
            _interrupt_best_effort(client, sid)
            return _current(batch_id)
        _advance(repo, task_id, "in_progress")
        return out
    except Exception as exc:                              # noqa: BLE001
        out = _set_if(batch_id, task_id, "starting", status="failed",
                      note=f"{type(exc).__name__}: {exc}"[:300])
        if created_sid:
            _interrupt_best_effort(client, created_sid)
        return out if out is not None else _current(batch_id)


def _bump_start_attempts(repo: str, task_id: str) -> None:
    """Count one refused start on the task itself.

    `attempts` is the start-refusal counter -- `_auto_dispatch` blocks a
    proposal task at three -- and the human's explicit re-run (the dispatch
    route) resets it to zero, which is what gives a blocked task a way back.
    A count derived from batch records could not be reset: those records are
    history and must keep their refusal notes.
    """
    try:
        from sweepbridge import advance, load_queue
        for t in load_queue(repo):
            if t.id == task_id:
                advance(repo, task_id, t.status, attempts=t.attempts + 1)
                return
    except Exception:                                     # noqa: BLE001
        pass    # a queue that cannot be updated must not fail the batch


def _activity(messages: list[dict]) -> str:
    """The last thing the agent said, for the detail view. Not a transcript."""
    for m in reversed(messages):
        if m.get("type") != "assistant":
            continue
        for part in m.get("content", []):
            text = part.get("text", "")
            if part.get("type") == "text" and text.strip():
                return text.strip()[:200]
    return ""


from session_runner import park_snapshot, poll_session  # noqa: F401 (park_snapshot re-exported)


def _refresh(client, e: batch_mod.Entry, repo: str = "") -> batch_mod.Entry:
    """The polling rule, in one place. A park wins over idle: a form or a
    permission request means the agent is mid-turn waiting for a human,
    whatever the previous message was."""
    session = client.session(e.session_id) or {}
    cost = float(session.get("cost", e.cost) or e.cost)
    res = poll_session(client, e.session_id)
    if res.state == "paused":
        raise ServiceUnavailable("OpenCode service unavailable")
    if res.state == "parked":
        parked_at = e.parked_at if e.status == "parked" and e.parked_at else _stamp()
        return replace(e, status="parked", cost=cost,
                       last_activity=e.last_activity, parked_at=parked_at,
                       question=res.park_snapshot)
    if res.state == "failed" and not res.outcome:
        return replace(e, status="failed", question=None, cost=cost,
                       last_activity=e.last_activity,
                       last_error_kind=res.error_kind,
                       note=f"poll failed for session {e.session_id}: {res.error_text}"[:300])
    msgs = list(res.messages)
    activity = _activity(msgs) or e.last_activity
    if res.state == "running":
        return replace(e, status="running", question=None, cost=cost,
                       last_activity=activity)
    # A turn has ended, so the session's cumulative usage is final for this
    # attempt. Record it before deciding the outcome: a failed turn burns
    # tokens too, and that is exactly the spend worth attributing.
    usage.record(session, role="dispatch", repo=repo or e.repo,
                 task_id=e.task_id, model=e.model, model_tier=e.model_tier,
                 extra={"entry_status": res.outcome})
    if res.state == "succeeded":
        return replace(e, status="proving", question=None, cost=cost,
                       last_activity=activity)
    import model_pool
    err_text = res.error_text
    kind = res.error_kind
    if getattr(e, "model_tier", "") == "free" and getattr(e, "model", "") and model_pool.is_failover_error(kind):
        model_pool.record_failure(e.model, err_text, kind=kind)
        prev_tried = tuple(getattr(e, "tried_free", ()) or ())
        next_tried = tuple(dict.fromkeys((*prev_tried, e.model)))
        return replace(
            e, status="queued", session_id="", question=None, cost=cost,
            last_activity=activity,
            tried_free=next_tried,
            failover_count=int(getattr(e, "failover_count", 0) or 0) + 1,
            last_error_kind=kind,
            note=f"retrying after {kind} on {e.model}"[:300],
        )
    detail = f": {err_text}" if err_text else ""
    return replace(e, status="failed", question=None, cost=cost,
                   last_activity=activity,
                   last_error_kind=kind,
                   note=f"session {e.session_id} {res.outcome}{detail}"[:300])


def poll_once(batch_id: str, client, path_for=None) -> batch_mod.Batch:
    """Poll live sessions once. A session that ends failed names itself and
    the tree is restored: its partial edits must not leak into the next task
    or leave the app repo dirty."""
    from registry import load as load_registry
    from sweepbridge import RepoLock
    path_for = path_for or (lambda repo: load_registry().path(repo))
    b = batch_mod.load(batch_id)
    cur = b
    for e in b.entries:
        if e.status not in ("running", "parked") or not e.session_id:
            continue
        try:
            fresh = _refresh(client, e, b.repo)
        except ServiceError as exc:
            fresh = replace(e, status="failed",
                            note=f"poll failed for session {e.session_id}: {exc}"[:300])
        except ServiceUnavailable:
            continue        # the service is down; the run is paused, not failed
        if fresh == e:
            continue
        with _BATCH_LOCK:
            cur = batch_mod.load(batch_id)
            cur_e = _entry(cur, e.task_id)
            if (cur_e.status not in ("running", "parked")
                    or cur_e.session_id != e.session_id):
                continue
            if fresh.status in ("failed", "queued"):
                lock = RepoLock(cur.repo, blocking=False)
                try:
                    lock.__enter__()
                except BlockingIOError:
                    pass
                else:
                    try:
                        _restore_worktree(cur.repo, path_for(cur.repo))
                    finally:
                        lock.__exit__(None, None, None)
            if fresh != cur_e:
                cur = replace(cur, entries=tuple(
                    fresh if x.task_id == e.task_id else x
                    for x in cur.entries))
                batch_mod.save(cur)
    return cur


def abort_entry(batch_id: str, task_id: str, client, repo_path: Path) -> batch_mod.Batch:
    """Abort one entry, serialized against the starter and the prover.

    If the repo lock is free, the previous behavior holds: interrupt, restore
    the tree, record the abort. If it is held, a proof is against this tree:
    the tree is left alone (restoring under a running Gradle was the bug) and
    the entry is CAS'd to aborted anyway -- every prove-stage write is a CAS
    against "proving", so the in-flight result is discarded.
    """
    from sweepbridge import RepoLock
    with _BATCH_LOCK:
        b = batch_mod.load(batch_id)
        e = _entry(b, task_id)
        if e.status not in batch_mod.ACTIVE:
            return b
        if e.session_id:
            try:
                client.interrupt(e.session_id)
            except (ServiceError, ServiceUnavailable):
                pass                    # a dead session is still aborted
        lock = RepoLock(b.repo, blocking=False)
        try:
            lock.__enter__()
        except BlockingIOError:
            return _set(
                b, task_id, status="aborted", question=None,
                note="aborted by hand (a proof was running; its result will "
                     "be discarded)")
        try:
            _restore_worktree(b.repo, Path(repo_path))
        finally:
            lock.__exit__(None, None, None)
        return _set(b, task_id, status="aborted", question=None,
                    note="aborted by hand")


def _reconcile_stranded(path_for) -> set[str]:
    """Fail entries whose process died with the restart; return batch ids.

    Client-free on purpose: a sessionless run and a `proving` entry with no
    recorded proof are stranded whether OpenCode is up or down. Each is
    failed by name and its tree restored here, or it would hold its repo
    busy forever.
    """
    touched: set[str] = set()
    for bid in batch_mod.list_batches():
        b = batch_mod.load(bid)
        entries = []
        changed = False
        for e in b.entries:
            if e.status in ("running", "starting") and not e.session_id:
                entries.append(replace(
                    e, status="failed",
                    note="interrupted: the server restarted while this ran"))
                changed = True
            elif e.status == "proving" and not e.proof:
                _restore_worktree(b.repo, path_for(b.repo))
                entries.append(replace(
                    e, status="failed",
                    note="interrupted by a restart before the proof recorded"))
                changed = True
            else:
                entries.append(e)
        if changed:
            batch_mod.save(replace(b, entries=tuple(entries)))
            touched.add(bid)
    return touched


def reconcile_stranded(path_for=None) -> int:
    """The client-free reconcile pass, for a startup with OpenCode down.

    `serve` runs this even when discovery cannot produce a client: a proof
    stranded by the restart must not keep its repo busy until the service
    comes back, which may be never.
    """
    from registry import load as load_registry
    path_for = path_for or (lambda repo: load_registry().path(repo))
    return len(_reconcile_stranded(path_for))


def reconcile(client, path_for=None) -> int:
    """Re-attach to the service after a restart. Returns batches touched.

    Sessions outlive foreman, so nothing is marked failed just because the
    server restarted. A `starting` row is re-prompted only if the session has
    no user message yet -- start_entry is idempotent, so a crash between
    create and save is recovered without double-briefing.

    The stranded pass (sessionless runs, and `proving` entries whose proof
    never recorded) runs first and is client-free; this function adds the
    session-backed passes on top. It is the stranded pass that a `proving`
    entry left by a restart mid-Gradle needs: the prover thread died with the
    process, so name it failed and restore the tree. `queued` entries are
    left alone -- they simply have not started.
    """
    from registry import load as load_registry
    path_for = path_for or (lambda repo: load_registry().path(repo))
    touched = _reconcile_stranded(path_for)
    for bid in batch_mod.list_batches():
        b = batch_mod.load(bid)
        changed = False
        # Half-started sessions next; start_entry reloads and saves the record.
        for e in b.entries:
            if e.status == "starting" and e.session_id:
                try:
                    start_entry(bid, e.task_id, client, path_for(b.repo))
                except (ServiceError, ServiceUnavailable):
                    pass
        b = batch_mod.load(bid)
        for e in b.entries:
            if e.status not in ("running", "parked") or not e.session_id:
                continue
            try:
                fresh = _refresh(client, e, b.repo)
                if fresh.status in ("failed", "queued"):
                    _restore_worktree(b.repo, path_for(b.repo))
                if fresh != e:
                    b = replace(b, entries=tuple(
                        fresh if x is e else x for x in b.entries))
                    changed = True
            except ServiceError as exc:
                _restore_worktree(b.repo, path_for(b.repo))
                b = replace(b, entries=tuple(
                    replace(e, status="failed",
                            note=f"reconcile failed for session {e.session_id}: "
                                 f"{exc}"[:300])
                    if x is e else x for x in b.entries))
                changed = True
            except ServiceUnavailable:
                continue        # paused until the service returns
        if changed:
            batch_mod.save(b)
            touched.add(bid)
    return len(touched)


def _escalate_or_block(b: batch_mod.Batch, task_id: str, note: str, *,
                       proof=_UNSET, attempts: int | None = None) -> batch_mod.Batch:
    """After a terminal proof failure, give a free-tier task one paid turn.

    A free model that cannot build a red-green proof is not evidence the task
    is unfixable. Requeue it with `failover_count=MAX_FREE_FAILOVERS` so
    `_start_next` forces the paid executor (or waits for paid quota under
    `free_only`) instead of blocking the task. Paid/unknown tiers block as
    before; the queue is only marked blocked when no paid turn remains.
    """
    import model_pool

    e = _entry(b, task_id)
    tier = str(getattr(e, "model_tier", "") or "")
    failovers = int(getattr(e, "failover_count", 0) or 0)
    if tier == "free" and failovers < model_pool.MAX_FREE_FAILOVERS:
        if getattr(e, "model", ""):
            model_pool.record_outcome(e.model, False)
        fields: dict = {
            "status": "queued", "session_id": "", "question": None,
            "attempts": 0, "model": "", "model_tier": "free",
            "failover_count": model_pool.MAX_FREE_FAILOVERS,
            "note": ("free proof failed; escalating to paid: " + note)[:300],
        }
        if proof is not _UNSET:
            fields["proof"] = proof
        out = _set_if(b.id, task_id, "proving", **fields)
        return out if out is not None else _current(b.id)

    fields = {"status": "failed", "note": note[:300],
              "attempts": e.attempts if attempts is None else attempts}
    if proof is not _UNSET:
        fields["proof"] = proof
    out = _set_if(b.id, task_id, "proving", **fields)
    if out is not None:
        _advance(b.repo, task_id, "blocked")
        return out
    return _current(b.id)


def _advance(repo: str, task_id: str, status: str) -> None:
    """Tell the queue. A rejected task is terminal, which is the point: a
    task whose defect is already gone should not come back on re-triage."""
    try:
        from sweepbridge import advance
        advance(repo, task_id, status)
    except Exception:                                     # noqa: BLE001
        pass    # a queue that cannot be updated must not fail the batch


def _scope_for(task) -> tuple[str, ...]:
    """The file paths the finding's evidence points at.

    Evidence refs look like `app/src/.../FilterBar.kt:51`; the `run-1:0001`
    shape is a screenshot and names no file. An empty result means nothing was
    named, and out-of-scope stays empty with it rather than guessing.
    """
    out = []
    for e in task.evidence:
        ref = str(e[1])
        path = ref.split(":")[0]
        if "/" in path:
            out.append(path)
    return tuple(out)


def _head_sha(repo_path: Path) -> str:
    res = subprocess.run(["git", "-C", str(repo_path), "rev-parse", "HEAD"],
                         capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
    return res.stdout.strip() if res.returncode == 0 else "HEAD"


def _restore_worktree(repo: str, repo_path: Path, ref: str = "HEAD") -> None:
    """Restore only the managed worktree (or a legacy checkout on `WORK_BRANCH`).

    Never runs `git reset --hard` or `git clean -fd` on a primary checkout
    sitting on `main` or another user branch.
    """
    repo_path = Path(repo_path)
    wt = worktree_path(repo)
    if is_linked_worktree(wt, repo_path):
        _restore(wt, ref)
        return
    if (repo_path / ".git").exists():
        br = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
        )
        if br.returncode == 0 and br.stdout.strip() == WORK_BRANCH:
            _restore(repo_path, ref)


def _restore(repo_path: Path, ref: str = "HEAD") -> None:
    """Undo a failed attempt so the rest of the batch can run.

    The precondition promised a clean tree; a half-finished edit breaks that
    for every later task and leaves the app repo dirty. `reset --hard` is
    what clears the mid-red state: the runner stages its
    `checkout HEAD~1 -- <file>` revert, and restoring the worktree from that
    dirty index (`checkout -- .`) leaves the staged revert behind -- the tree
    stays "not clean" and a later commit would carry the half-reverted fix.
    The lock is held and the tree was clean at the start, so `ref` (default
    HEAD, or `pre_attempt_sha` after a committed failed attempt) is exact.
    """
    target = ref or "HEAD"
    subprocess.run(["git", "-C", str(repo_path), "reset", "--hard", target],
                   capture_output=True, timeout=GIT_TIMEOUT_S)
    subprocess.run(["git", "-C", str(repo_path), "clean", "-fd"],
                   capture_output=True, timeout=GIT_TIMEOUT_S)


def _task(repo: str, task_id: str):
    for t in load_queue(repo):
        if t.id == task_id:
            return t
    raise ValueError(f"{repo}: no queued task {task_id!r}")


def _feedback(proof, verdict, gate) -> str:
    lines = ["The automated proof failed. Fix the problem it found, then stop.",
             "Leave .foreman-test naming the covering test, as before."]
    if verdict is not None and not verdict.ok:
        lines.append("Proof verdict: " + "; ".join(verdict.failures))
    if proof is not None:
        lines.append(f"Red: exit {proof.red.exit_code} tests={proof.red.test_count} "
                     f"failures={proof.red.failures}")
        lines.append(f"Green: exit {proof.green.exit_code} tests={proof.green.test_count} "
                     f"failures={proof.green.failures}")
        tail = (proof.green.stdout or "")[-1200:]
        if tail:
            lines.append("Output tail:\n" + tail)
    if gate is not None and not gate.passed:
        lines.append("Gate: " + gate.reason)
    return "\n".join(lines)


def prove_entry(batch_id: str, task_id: str, client, run, repo_path: Path) -> batch_mod.Batch:
    """Prove under the repo lock; a held lock defers to a later tick."""
    from sweepbridge import RepoLock
    b = batch_mod.load(batch_id)
    lock = RepoLock(b.repo, blocking=False)
    try:
        lock.__enter__()
    except BlockingIOError:
        return b
    try:
        try:
            wt = ensure_worktree(b.repo, Path(repo_path))
        except Refusal as exc:
            out = _set_if(batch_id, task_id, "proving", status="failed",
                          note=str(exc)[:300])
            return out if out is not None else _current(batch_id)
        return _prove_locked(b, task_id, client, run, wt)
    finally:
        lock.__exit__(None, None, None)


def _current(batch_id: str) -> batch_mod.Batch:
    """The record as it stands; what a CAS-refused prover returns."""
    return batch_mod.load(batch_id)


def _plan_gate_only(task, repo_path: Path) -> bool:
    """A plan task with no covering test takes the documented gate-only path.

    An empty marker is the same as no marker; an `ALREADY FIXED` marker must
    keep its ordinary rejection path. A marker naming a test keeps red-green.
    """
    if getattr(task, "rule_id", "") != PLAN_TASK_RULE:
        return False
    marker = Path(repo_path) / NAMED_TEST_FILE
    if not marker.is_file():
        return True
    try:
        text = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    if text.upper().startswith("ALREADY FIXED"):
        return False
    if not text:
        try:
            marker.unlink()
        except OSError:
            pass
        return True
    return False


def _plan_feedback(gate=None, no_change: bool = False) -> str:
    if no_change:
        return ("You made no change, so there is nothing to gate. Implement the "
                "plan task, leave the change in the working tree, and stop. "
                "`.foreman-test` may stay absent when no single test covers it.")
    lines = ["The full-suite gate failed. Fix the problem it found, then stop.",
             "For this plan task `.foreman-test` may stay absent; the gate is "
             "the proof."]
    if gate is not None:
        lines.append("Gate: " + gate.reason)
    return "\n".join(lines)


def _retry_or_block_plan(b: batch_mod.Batch, task_id: str, client,
                         batch_id: str, note: str, feedback: str) -> batch_mod.Batch:
    """Feed a failed plan-task gate back once, or block after the third try."""
    e = _entry(b, task_id)
    if e.attempts < MAX_ATTEMPTS:
        try:
            client.prompt(e.session_id, feedback)
        except (ServiceError, ServiceUnavailable) as exc:
            out = _set_if(batch_id, task_id, "proving", status="failed",
                          note=f"feedback prompt failed: {exc}"[:300])
            return out if out is not None else _current(batch_id)
        out = _set_if(batch_id, task_id, "proving", status="running",
                      attempts=e.attempts + 1, note=note[:300])
        return out if out is not None else _current(batch_id)
    return _escalate_or_block(b, task_id, note, attempts=e.attempts)


def _prove_plan_gate(b: batch_mod.Batch, task_id: str, client, run,
                     repo_path: Path, commit_title: str = "") -> batch_mod.Batch:
    """The no-covering-test plan path: commit, then two full-suite gates.

    This deliberately does not manufacture a red-green proof. The design's
    guarantee for these tasks is the project's own test+lint gate, run at the
    committed tree; the Landing page re-runs it before merging.
    """
    e = _entry(b, task_id)
    if e.status != "proving":
        return b
    batch_id = b.id
    dirty = subprocess.run(["git", "-C", str(repo_path), "status",
                            "--porcelain"], capture_output=True, text=True,
                           timeout=GIT_TIMEOUT_S).stdout
    if not dirty.strip():
        return _retry_or_block_plan(
            b, task_id, client, batch_id,
            "no change landed: the plan task made no edit",
            _plan_feedback(no_change=True))
    pre_attempt_sha = _head_sha(Path(repo_path))
    try:
        subprocess.run(["git", "-C", str(repo_path), "add", "-A"],
                       check=True, timeout=GIT_TIMEOUT_S)
        subprocess.run(["git", "-C", str(repo_path), "commit", "-qm",
                        format_commit_message(b.repo, task_id, commit_title)],
                       check=True, timeout=GIT_TIMEOUT_S)
        gate = run_gate(Path(repo_path), run)
        out = _set_gate(batch_id, task_id, gate)
        if out is None:
            _restore(Path(repo_path), pre_attempt_sha)
            return _current(batch_id)
        if gate.passed:
            out = _set_if(batch_id, task_id, "proving", status="done",
                          note="full-suite gate passed (no covering test)",
                          proof=None)
            if out is not None:
                if getattr(e, "model_tier", "") == "free" and getattr(e, "model", ""):
                    import model_pool
                    model_pool.record_outcome(e.model, True)
                _advance(b.repo, task_id, "done")
                return out
            _restore(Path(repo_path), pre_attempt_sha)
            return _current(batch_id)
        _restore(Path(repo_path), pre_attempt_sha)
        return _retry_or_block_plan(
            b, task_id, client, batch_id,
            f"gate: {gate.reason}"[:300], _plan_feedback(gate))
    except Exception as exc:                              # noqa: BLE001
        _restore(Path(repo_path), pre_attempt_sha)
        out = _set_if(batch_id, task_id, "proving", status="failed",
                      note=f"{type(exc).__name__}: {exc}"[:300], proof=None)
        return out if out is not None else _current(batch_id)


def _prove_locked(b: batch_mod.Batch, task_id: str, client, run,
                  repo_path: Path) -> batch_mod.Batch:
    """A turn ended succeeded. Prove it, gate it, or feed the failure back.

    Every write is a compare-and-set against "proving". If the human aborted
    while Gradle ran, the abort stands, this result is discarded, and the
    prover stops without touching the record again.
    """
    e = _entry(b, task_id)
    if e.status != "proving":
        return b
    batch_id = b.id
    task = _task(b.repo, task_id)
    if _plan_gate_only(task, repo_path):
        return _prove_plan_gate(b, task_id, client, run, Path(repo_path),
                                commit_title=task.summary)
    pre_attempt_sha = _head_sha(Path(repo_path))
    proof = None
    verdict = None
    gate = None
    try:
        proof = prove_from_tree(b.repo, task_id, repo_path, run,
                                scope=_scope_for(task),
                                commit_title=task.summary)
        verdict = verify(proof)
        if verdict.ok:
            gate = run_gate(Path(repo_path), run)
            # The gate ran: the record says so, whether it passed or not.
            b = _set_gate(batch_id, task_id, gate)
            if b is None:
                _restore(Path(repo_path), pre_attempt_sha)
                return _current(batch_id)
            if gate.passed:
                out = _set_if(batch_id, task_id, "proving", status="done",
                              note="", proof=dataclasses.asdict(proof))
                if out is not None:
                    if getattr(e, "model_tier", "") == "free" and getattr(e, "model", ""):
                        import model_pool
                        model_pool.record_outcome(e.model, True)
                    _advance(b.repo, task_id, "done")
                    return out
                _restore(Path(repo_path), pre_attempt_sha)
                return _current(batch_id)
    except AlreadyFixed as exc:
        out = _set_if(batch_id, task_id, "proving", status="rejected",
                      note=str(exc)[:300], proof=None)
        if out is not None:
            _advance(b.repo, task_id, "rejected")
            return out
        return _current(batch_id)
    except Exception as exc:                              # noqa: BLE001
        _restore(Path(repo_path), pre_attempt_sha)
        out = _set_if(batch_id, task_id, "proving", status="failed",
                      note=f"{type(exc).__name__}: {exc}"[:300], proof=None)
        return out if out is not None else _current(batch_id)

    _restore(Path(repo_path), pre_attempt_sha)
    failures = list(verdict.failures) if verdict else []
    if gate is not None and not gate.passed:
        failures.append(f"gate: {gate.reason}")
    note = "; ".join(failures)[:300]
    payload = dataclasses.asdict(proof) if proof else None
    if e.attempts < MAX_ATTEMPTS:
        try:
            client.prompt(e.session_id, _feedback(proof, verdict, gate))
        except (ServiceError, ServiceUnavailable) as exc:
            out = _set_if(batch_id, task_id, "proving", status="failed",
                          note=f"feedback prompt failed: {exc}"[:300],
                          proof=payload)
            return out if out is not None else _current(batch_id)
        out = _set_if(batch_id, task_id, "proving", status="running",
                      attempts=e.attempts + 1, note=note, proof=payload,
                      question=None)
        return out if out is not None else _current(batch_id)
    return _escalate_or_block(b, task_id, note,
                              proof=payload, attempts=e.attempts)


def prove_and_record(repo: str, task_id: str, app_root: Path,
                     run: Callable = None, test_name: str = "",
                     started: str = "") -> "batch_mod.Batch":
    """Prove the change in the tree and record it as a one-entry batch.

    One implementation for both callers: `foreman.py prove` and the Prove
    button. Duplicating it would let the CLI and the button disagree about
    what a proof is, which is the one thing this project cannot afford.
    """
    from proof import verify
    from runner import prove_task, run_gradle
    from sweepbridge import RepoLock

    run = run or run_gradle
    app_root = Path(app_root)
    task = _task(repo, task_id) if any(t.id == task_id for t in load_queue(repo)) else None

    b = batch_mod.new_batch(repo, [task_id], started or _stamp())
    entry = Entry(task_id=task_id, repo=repo, status="running", note="", proof=None)
    batch_mod.save(dataclasses.replace(b, entries=(entry,)))
    lock = RepoLock(repo, blocking=False)
    try:
        lock.__enter__()
    except BlockingIOError:
        entry = dataclasses.replace(
            entry, status="failed",
            note=f"Refusal: {repo}: another worker holds the lock"[:300])
        out = dataclasses.replace(b, entries=(entry,))
        batch_mod.save(out)
        return out
    try:
        try:
            p = prove_task(repo, task_id, app_root, run, test_name=test_name,
                           scope=_scope_for(task) if task is not None else (),
                           lock_held=True,
                           commit_title=task.summary if task is not None else "")
            v = verify(p)
            entry = dataclasses.replace(
                entry, status="done" if v.ok else "failed",
                note="" if v.ok else "; ".join(v.failures)[:300],
                proof=dataclasses.asdict(p))
        except Exception as exc:                              # noqa: BLE001
            entry = dataclasses.replace(entry, status="failed",
                                        note=f"{type(exc).__name__}: {exc}"[:300])

        # Only gate a proof that passed; gating a refusal costs two Gradle runs
        # to learn nothing.
        if entry.status != "done":
            out = dataclasses.replace(b, entries=(entry,))
            batch_mod.save(out)
            return out

        g = run_gate(app_root, run)
        out = dataclasses.replace(b, entries=(entry,), gate={
            "passed": g.passed, "reason": g.reason,
            "runs": [dataclasses.asdict(r) for r in g.runs]})
        batch_mod.save(out)
        return out
    finally:
        lock.__exit__(None, None, None)


def _stamp() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
