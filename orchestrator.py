"""Background orchestration, concurrency locks, stage ticks, and startup reconciliation.

Extracted from `server.py` so HTTP/UI routes and scheduling/execution live in
separate modules. `server.py` binds itself as host via `bind_host(server)` and
re-exports the shared mutable containers and functions so existing callers and
test monkeypatches on `server.*` continue to work unchanged.
"""
from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
import queue
import re
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

import sweepbridge  # noqa: F401
import appstate
import auto_answer
import autopilot
import batch as batch_mod
import budget
import critique
import critique_review
import dispatch
import factory
import install
import landing
import model_pool
import patterns
import probe
import proposals
import quota
import registry
import repair
from bundle import read_bundle
from device import Refusal as DeviceRefusal
from runner import GIT_TIMEOUT_S, Refusal, cleanup_worktree, prune_worktrees, worktree_path
from sweepbridge import RepoLock, TERMINAL, advance, load_queue

_HOST = None


def bind_host(host_module) -> None:
    """Register the `server` module so test monkeypatches on `server.*` resolve here."""
    global _HOST
    _HOST = host_module


def _h(name: str, default):
    return getattr(_HOST, name) if _HOST is not None and hasattr(_HOST, name) else default


def _default_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_registry():
    return registry.load()


def _default_runs_dir() -> Path:
    return appstate.RUNS_DIR


def _default_app_root(repo: str) -> Path:
    return _h("_registry", _default_registry)().path(repo)


# --- Shared mutable locks, claim sets, and queues (re-exported by server.py) ---

_DISPATCH_LOCK = threading.Lock()
_PROPOSALS_LOCK = threading.Lock()
_PROBE_LOCK = threading.Lock()
_DEVICE_LOCK = threading.Lock()
_CRITIQUE_REVIEW_LOCK = threading.Lock()
_AUTO_ANSWER_LOCK = threading.Lock()
_PROVE_LOCK = threading.Lock()

_INSTALL_JOB = {"id": ""}
_ACTIVE_PROBE_SERIALS: dict[str, str] = {}
_HAND_PROVE_WAITING: set[str] = set()
_AUTOLAND_WAITING: set[str] = set()
_REPAIR_STARTING: set[str] = set()
_HUNT_STARTING: set[str] = set()
_CRITIQUE_STARTING: set[str] = set()
_DISPATCH_STARTING: set[str] = set()
_LANDING: set[str] = set()
_CRITIQUE_REVIEW_ACTIVE: set[str] = set()
_AUTO_ANSWER_ACTIVE: set[tuple[str, str]] = set()

_PROVE_QUEUE: queue.Queue = queue.Queue()
_PROVE_QUEUED: set = set()
_PROVE_REPOS: dict = {}
_REPO_WORKER_LOCKS_GUARD = threading.Lock()
_REPO_WORKER_LOCKS: dict[str, threading.Lock] = {}

_LIVE_ENTRY_STATES = ("starting", "running", "parked", "proving")
_CONTRACT_RULE_RE = re.compile(r"^s\d+-")
MAX_AUTO_APPROVE_PER_TICK = 10

_LAST_FREE_POOL_SYNC = 0.0
_FREE_POOL_SYNC_INTERVAL_S = 1800.0


# --- Record readers & concurrency accounting ---

def _critiques_or_warn() -> list:
    fn = _h("_critiques_or_warn", None)
    if fn is not None and fn is not _critiques_or_warn:
        return fn()
    return critique.load_all()[0]


def _probes_or_warn() -> list:
    fn = _h("_probes_or_warn", None)
    if fn is not None and fn is not _probes_or_warn:
        return fn()
    return probe.load_all()[0]


def _repairs_or_warn() -> list:
    fn = _h("_repairs_or_warn", None)
    if fn is not None and fn is not _repairs_or_warn:
        return fn()
    return repair.load_all()[0]


def _active_critique(repo: str) -> bool:
    fn = _h("_active_critique", None)
    if fn is not None and fn is not _active_critique:
        return fn(repo)
    return any(c.repo == repo and c.status in ("running", "parked")
               for c in _critiques_or_warn())


def _active_critique_repos() -> set[str]:
    fn = _h("_active_critique_repos", None)
    if fn is not None and fn is not _active_critique_repos:
        return fn()
    return {c.repo for c in _critiques_or_warn()
            if c.status in ("running", "parked")}


def _is_waiting_autopilot_batch(b) -> bool:
    if getattr(b, "origin", "") != "autopilot":
        return False
    has_queued = any(e.status == "queued" for e in b.entries)
    has_live = any(e.status in _LIVE_ENTRY_STATES for e in b.entries)
    return has_queued and not has_live


def _active_batch_repos(*, include_waiting_autopilot: bool = False) -> set[str]:
    active = set()
    for bid in batch_mod.list_batches():
        try:
            b = batch_mod.load(bid)
        except ValueError:
            continue
        if not include_waiting_autopilot and _is_waiting_autopilot_batch(b):
            continue
        if any(e.status in batch_mod.ACTIVE for e in b.entries):
            active.add(b.repo)
    return active


def _other_work_busy_on_repo(repo: str, *, exclude_batch_id: str = "") -> bool:
    if (repo in _HAND_PROVE_WAITING or repo in _AUTOLAND_WAITING
            or repo in _REPAIR_STARTING or repo in _HUNT_STARTING
            or repo in _CRITIQUE_STARTING or repo in _DISPATCH_STARTING
            or repo in _LANDING or repo in _repair_repos()
            or _active_critique(repo) or probe.active_for(repo) is not None):
        return True
    for bid in batch_mod.list_batches():
        if bid == exclude_batch_id:
            continue
        try:
            other = batch_mod.load(bid)
        except ValueError:
            continue
        if other.repo != repo:
            continue
        if _is_waiting_autopilot_batch(other):
            continue
        if any(e.status in batch_mod.ACTIVE for e in other.entries):
            return True
    return False


def _paid_quota_allowed(reg, c) -> bool:
    if not autopilot.uses_opencode_go(reg):
        return True
    try:
        ap_cfg = autopilot.load_config()
        reserve = ap_cfg.user_reserve_pct
    except (OSError, ValueError):
        reserve = 40.0
    qev = quota.current_evaluation(c, user_reserve_pct=reserve)
    return bool(qev.paid_allowed)


def _repair_repos() -> set[str]:
    return {r.repo for r in _repairs_or_warn()
            if r.status in ("running", "parked")}


def _busy_repos(*, include_waiting_autopilot: bool = False) -> set[str]:
    return (set(_HAND_PROVE_WAITING) | set(_AUTOLAND_WAITING)
            | set(_REPAIR_STARTING) | set(_HUNT_STARTING)
            | set(_CRITIQUE_STARTING) | set(_DISPATCH_STARTING)
            | _active_batch_repos(include_waiting_autopilot=include_waiting_autopilot)
            | set(_LANDING) | _repair_repos())


def _action_busy_reason(repo: str, *, include_probe: bool = True,
                        include_install: bool = True) -> str | None:
    if repo in _busy_repos() or _active_critique(repo):
        return "a run is active for this repo"
    if include_probe and probe.active_for(repo) is not None:
        return "a probe is active for this repo"
    if include_install and _INSTALL_JOB["id"]:
        return "an install is active"
    return None


def _live_batch_repos() -> set[str]:
    live = set()
    for bid in batch_mod.list_batches():
        try:
            b = batch_mod.load(bid)
        except ValueError:
            continue
        if any(e.status in _LIVE_ENTRY_STATES for e in b.entries):
            live.add(b.repo)
    return live


def _queued_batch_repos() -> set[str]:
    queued = set()
    for bid in batch_mod.list_batches():
        try:
            b = batch_mod.load(bid)
        except ValueError:
            continue
        states = {e.status for e in b.entries}
        if "queued" in states and not states.intersection(_LIVE_ENTRY_STATES):
            queued.add(b.repo)
    return queued


def _critique_count() -> int:
    return sum(1 for c in _critiques_or_warn() if c.status in ("running", "parked"))


def _probe_count() -> int:
    return sum(1 for p in _probes_or_warn() if p.status in ("running", "parked"))


def _repair_count() -> int:
    return sum(1 for r in _repairs_or_warn() if r.status in ("running", "parked"))


def _probes_active() -> int:
    return sum(1 for p in _probes_or_warn() if p.status == "running")


def _probe_serial_in_use(serial: str, reg, override: str) -> str:
    live_ids: set[str] = set()
    blocker = ""
    for other in _probes_or_warn():
        if other.status not in ("running", "parked"):
            continue
        live_ids.add(other.id)
        other_serial = (
            _ACTIVE_PROBE_SERIALS.get(other.id)
            or probe.serial_for(other.app, reg, override)
        )
        if other_serial == serial and not blocker:
            blocker = other.app
    for stale in list(_ACTIVE_PROBE_SERIALS):
        if stale not in live_ids:
            _ACTIVE_PROBE_SERIALS.pop(stale, None)
    return blocker


def _repo_busy_reason(repo: str) -> str:
    if repo in _HAND_PROVE_WAITING:
        return "a hand proof is waiting"
    if repo in _AUTOLAND_WAITING:
        return "an auto-land is waiting"
    if repo in _active_batch_repos():
        return "a batch is live"
    if repo in _LANDING:
        return "a landing is in flight"
    if _active_critique(repo):
        return "a critique is live"
    return ""


def _session_count(exclude: set[str] | None = None) -> int:
    live = set(_h("_live_batch_repos", _live_batch_repos)()) | set(_DISPATCH_STARTING)
    if exclude:
        live -= exclude
    extra = 0
    if _CRITIQUE_STARTING:
        extra += len(_CRITIQUE_STARTING - _active_critique_repos())
    if _REPAIR_STARTING:
        extra += len(_REPAIR_STARTING - _repair_repos())
    if _HUNT_STARTING:
        active_probes = {p.app for p in _probes_or_warn()
                         if p.status in ("running", "parked")}
        extra += len(_HUNT_STARTING - active_probes)
    return (
        len(live)
        + extra
        + _h("_critique_count", _critique_count)()
        + _h("_probe_count", _probe_count)()
        + _h("_repair_count", _repair_count)()
    )


# --- Autopilot mode & queued critique resumption ---

def _current_ap_mode(reg, c):
    try:
        ap_cfg = autopilot.load_config()
    except (OSError, ValueError):
        return "paused", "invalid autopilot config", None, None
    qev = (quota.current_evaluation(c, user_reserve_pct=ap_cfg.user_reserve_pct)
           if autopilot.uses_opencode_go(reg) else None)
    mode, reason = autopilot.shift_mode(ap_cfg, reg, quota_eval=qev, client=c)
    return mode, reason, ap_cfg, qev


def _resume_queued_critiques(c, reg, ap_mode: str) -> int:
    import opencode_client
    if _INSTALL_JOB["id"] or _probe_count() > 0:
        return 0
    runs_dir_fn = _h("_runs_dir", _default_runs_dir)
    resumed = 0
    for crit in _critiques_or_warn():
        if crit.status != "queued":
            continue
        if crit.repo not in reg.names():
            critique.replace_and_save(crit, status="failed", note="unknown repo")
            continue
        is_auto = (getattr(crit, "origin", "") == "autopilot")
        if is_auto and ap_mode == "paused":
            continue
        with _DISPATCH_LOCK:
            if _session_count() >= reg.max_concurrent:
                break
            busy = _busy_repos() | {
                cr.repo for cr in _critiques_or_warn() if cr.status in ("running", "parked")
            }
            if crit.repo in busy or probe.active_for(crit.repo) is not None:
                continue
            _CRITIQUE_STARTING.add(crit.repo)
        try:
            allow_paid = (not is_auto) or (ap_mode == "full") or (not autopilot.uses_opencode_go(reg))
            tried = set(getattr(crit, "tried_free", ()) or ())
            if int(getattr(crit, "failover_count", 0) or 0) >= model_pool.MAX_FREE_FAILOVERS:
                crit_ref, crit_tier = (reg.model, "paid") if allow_paid else (None, "exhausted")
            else:
                crit_ref, crit_tier = model_pool.resolve_for_role(
                    reg, "critique", allow_paid_fallback=allow_paid, exclude=tried,
                )
            if crit_ref is None:
                if crit.note != "waiting for free model or paid quota":
                    critique.replace_and_save(crit, note="waiting for free model or paid quota")
                continue
            try:
                bnd = read_bundle(runs_dir_fn() / crit.bundle)
            except (OSError, ValueError) as exc:
                critique.replace_and_save(crit, status="failed", note=f"bundle unavailable: {exc}"[:300])
                continue
            routes: dict[str, int] = {}
            for s in bnd.shots:
                routes[s.route] = routes.get(s.route, 0) + 1
            try:
                critique.restart_queued(
                    crit, reg.path(crit.repo), [s.name for s in bnd.shots], routes,
                    c, crit_ref, critique.CRITIQUE_PERMISSIONS(reg.path(crit.repo)),
                    model_tier=crit_tier,
                )
                resumed += 1
            except opencode_client.ServiceError as exc:
                critique.replace_and_save(
                    crit, status="failed",
                    error_kind=model_pool.classify_error(str(exc)),
                    note=f"restart failed: {exc}"[:300],
                )
            except (opencode_client.ServiceUnavailable, OSError, ValueError):
                continue
        finally:
            with _DISPATCH_LOCK:
                _CRITIQUE_STARTING.discard(crit.repo)
    return resumed


# --- Main poll tick ---

def tick() -> int:
    """One pass: advance critiques, review/ingest inboxes, advance sessions,
    start queued tasks, and run autopilot stages."""
    import opencode_client
    safe_cli = _h("safe_client", lambda: None)
    reg_fn = _h("_registry", _default_registry)
    runs_dir_fn = _h("_runs_dir", _default_runs_dir)

    c = safe_cli()
    done = 0
    reg_now = reg_fn()
    ap_mode, _, _, _ = _current_ap_mode(reg_now, c)
    if c is not None:
        for crit in _critiques_or_warn():
            if crit.status in ("running", "parked"):
                prev_status = crit.status
                fresh_c = critique.poll(crit, c)
                if prev_status != "done" and fresh_c.status == "done":
                    if fresh_c.bundle:
                        autopilot.update_state(
                            lambda s, r=fresh_c.repo, b=fresh_c.bundle: s.setdefault("last_critiqued_bundle", {}).__setitem__(r, b)
                        )
                    if fresh_c.model_tier != "free":
                        quota.invalidate_cache()
                done += 1
        for prob in _probes_or_warn():
            if prob.status in ("running", "parked"):
                try:
                    app_path = reg_now.path(prob.app)
                except (KeyError, ValueError):
                    app_path = None
                prev_s = prob.status
                fresh_p = probe.poll(prob, c, app_path=app_path)
                if prev_s != fresh_p.status and fresh_p.status in ("done", "failed"):
                    if fresh_p.status == "done":
                        sha = getattr(fresh_p, "build_sha", "") or (
                            autopilot._repo_head_sha(app_path) if app_path is not None else ""
                        )
                        if sha:
                            autopilot.update_state(
                                lambda s, r=fresh_p.app, sh=sha: s.setdefault("last_hunt_sha", {}).__setitem__(r, sh)
                            )
                    quota.invalidate_cache()
                done += 1
        for rep in _repairs_or_warn():
            if rep.status in ("running", "parked"):
                prev_s = rep.status
                fresh_r = repair.poll(rep, c)
                if prev_s != fresh_r.status and fresh_r.status in ("done", "failed"):
                    quota.invalidate_cache()
                done += 1
        done += _resume_queued_critiques(c, reg_now, ap_mode)

    # Skeptical peer-review gate for finished critique inboxes.
    # Evaluate `review_gate` even when `c is None` so a brief OpenCode outage
    # holds unreviewed inboxes in `skip_ingest` instead of bypassing review.
    skip_ingest: set[str] = set()
    reg = reg_fn()
    can_spend_paid = _paid_quota_allowed(reg, c) if c is not None else False
    with _CRITIQUE_REVIEW_LOCK:
        active_reviews = set(_CRITIQUE_REVIEW_ACTIVE)
    for crit in _critiques_or_warn():
        if crit.status != "done" or not critique.inbox_path(crit).is_file():
            continue
        if crit.repo not in reg.names():
            continue
        gate = critique_review.review_gate(crit.id, active_ids=active_reviews)
        if gate == "ingest":
            continue
        skip_ingest.add(crit.id)
        if c is not None and gate == "spawn" and can_spend_paid:
            spawn_fn = _h("_spawn_critique_review", _spawn_critique_review)
            if spawn_fn(crit, reg.path(crit.repo), reg.effective_reviewer_model()):
                done += 1

    with _PROPOSALS_LOCK:
        ingested_now = critique.ingest_all(runs_dir_fn(), skip_ids=skip_ingest)
        done += ingested_now
        if ingested_now > 0:
            done += _auto_approve_reviewed_critiques()

    if c is None:
        return done     # nothing else can advance without the service

    for bid in batch_mod.list_batches():
        try:
            prev_b = batch_mod.load(bid)
            b = dispatch.poll_once(bid, c)
            for pe, ne in zip(prev_b.entries, b.entries):
                if pe.status in ("running", "parked") and ne.status in ("proving", "failed") and ne.model_tier != "free":
                    quota.invalidate_cache()
        except (opencode_client.ServiceUnavailable, ValueError):
            continue
        for e in b.entries:
            if e.status == "proving":
                _enqueue_prove(bid, e.task_id)
                done += 1
        if _start_next(bid, c):
            done += 1
    done += _auto_dispatch(c)
    done += _auto_answer_tick(c)
    done += _auto_land_tick(c)
    done += _autopilot_tick(c)
    return done


# --- Critique review, auto-answer, autoland, dispatch, autopilot ---

def _task_spec_for_id(repo: str, task_id: str) -> str:
    if not task_id:
        return ""
    for t in load_queue(repo):
        if t.id == task_id:
            ev = "\n".join(f"  - {x[1]}: {x[2]}" for x in (t.evidence or ()))
            detail = getattr(t, "detail", "") or ""
            return f"Task {t.id}: {t.summary}\n{detail}\n{ev}".strip()
    return ""


def _auto_approve_reviewed_critiques() -> int:
    try:
        reg = _h("_registry", _default_registry)()
        safe_cli = _h("safe_client", lambda: None)
        ap_mode, _, ap_cfg, _ = _current_ap_mode(reg, safe_cli())
        if ap_cfg is None or not ap_cfg.auto_approve_reviewed or ap_mode == "paused":
            return 0
    except (OSError, ValueError):
        return 0
    remaining = MAX_AUTO_APPROVE_PER_TICK
    approved = 0
    for crit in _critiques_or_warn():
        if remaining <= 0:
            break
        if crit.status != "done":
            continue
        rec = critique_review.load(crit.id)
        if rec is None or rec.status != "done" or not rec.auto_approved_titles:
            continue
        n = critique_review.apply_auto_approvals(
            crit.repo, rec.auto_approved_titles, limit=remaining,
        )
        approved += n
        remaining -= n
    return approved


def _spawn_critique_review(crit, repo_path: Path, reviewer_model: dict | None) -> bool:
    with _CRITIQUE_REVIEW_LOCK:
        if crit.id in _CRITIQUE_REVIEW_ACTIVE:
            return False
        if critique_review.review_gate(crit.id, active_ids=_CRITIQUE_REVIEW_ACTIVE) != "spawn":
            return False
        _CRITIQUE_REVIEW_ACTIVE.add(crit.id)

    def _run() -> None:
        try:
            c = _h("safe_client", lambda: None)()
            if c is None:
                return
            critique_review.review_inbox(crit, repo_path, c, reviewer_model)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        finally:
            with _CRITIQUE_REVIEW_LOCK:
                _CRITIQUE_REVIEW_ACTIVE.discard(crit.id)

    threading.Thread(target=_run, daemon=True).start()
    return True


def _spawn_auto_answer(
    *,
    repo: str,
    repo_path: Path,
    source_kind: str,
    source_id: str,
    task_id: str,
    lineage_id: str,
    session_id: str,
    form_id: str,
    task_spec: str,
    model: dict | None,
    reviewer_model: dict | None = None,
    proposer_fallback: dict | None = None,
    proposer_tier: str = "",
    free_pool: tuple[dict, ...] = (),
) -> bool:
    key = (session_id, form_id)
    with _AUTO_ANSWER_LOCK:
        if key in _AUTO_ANSWER_ACTIVE:
            return False
        if auto_answer.find_for_form(session_id, form_id) is not None:
            return False
        _AUTO_ANSWER_ACTIVE.add(key)

    def _run() -> None:
        try:
            c = _h("safe_client", lambda: None)()
            auto_answer.resolve_question(
                repo=repo,
                repo_path=repo_path,
                source_kind=source_kind,
                source_id=source_id,
                task_id=task_id,
                lineage_id=lineage_id,
                session_id=session_id,
                form_id=form_id,
                client=c,
                model=model,
                reviewer_model=reviewer_model,
                proposer_fallback=proposer_fallback,
                proposer_tier=proposer_tier,
                free_pool=free_pool,
                task_spec=task_spec,
            )
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        finally:
            with _AUTO_ANSWER_LOCK:
                _AUTO_ANSWER_ACTIVE.discard(key)

    threading.Thread(target=_run, daemon=True).start()
    return True


def _live_form_id(c, session_id: str) -> str:
    import opencode_client
    try:
        forms = c.forms(session_id, ok404=True)
    except (opencode_client.ServiceError, opencode_client.ServiceUnavailable, OSError):
        return ""
    if not forms:
        return ""
    return str(forms[0].get("id") or "")


def _auto_answer_tick(c) -> int:
    if c is None:
        return 0
    reg = _h("_registry", _default_registry)()
    if not _paid_quota_allowed(reg, c):
        return 0
    eff_pool = model_pool.effective_free_pool(reg)
    started = 0
    for bid in batch_mod.list_batches():
        try:
            b = batch_mod.load(bid)
        except ValueError:
            continue
        entry = reg.apps.get(b.repo)
        if entry is None or not entry.package or not reg.auto_answer_for(b.repo):
            continue
        for e in b.entries:
            if e.status != "parked" or not e.session_id:
                continue
            q = e.question if isinstance(e.question, dict) else {}
            if q.get("kind") != "question":
                continue
            form_id = _live_form_id(c, e.session_id)
            if not form_id:
                continue
            prop_model, prop_tier = model_pool.resolve_for_role(
                reg, "auto_answer_proposer", allow_paid_fallback=True,
            )
            if _spawn_auto_answer(
                repo=b.repo,
                repo_path=entry.path,
                source_kind="batch",
                source_id=bid,
                task_id=e.task_id,
                lineage_id="",
                session_id=e.session_id,
                form_id=form_id,
                task_spec=_task_spec_for_id(b.repo, e.task_id),
                model=prop_model,
                reviewer_model=reg.effective_reviewer_model(),
                proposer_fallback=reg.model if prop_tier == "free" else None,
                proposer_tier=prop_tier,
                free_pool=eff_pool,
            ):
                started += 1

    for r in _repairs_or_warn():
        if r.status != "parked" or not r.session_id:
            continue
        entry = reg.apps.get(r.repo)
        if entry is None or not entry.package or not reg.auto_answer_for(r.repo):
            continue
        q = r.question if isinstance(r.question, dict) else {}
        if q.get("kind") != "question":
            continue
        form_id = _live_form_id(c, r.session_id)
        if not form_id:
            continue
        prop_model, prop_tier = model_pool.resolve_for_role(
            reg, "auto_answer_proposer", allow_paid_fallback=True,
        )
        if _spawn_auto_answer(
            repo=r.repo,
            repo_path=entry.path,
            source_kind="repair",
            source_id=r.id,
            task_id="",
            lineage_id=getattr(r, "lineage_id", ""),
            session_id=r.session_id,
            form_id=form_id,
            task_spec=f"Repair for landing {r.landing}",
            model=prop_model,
            reviewer_model=reg.effective_reviewer_model(),
            proposer_fallback=reg.model if prop_tier == "free" else None,
            proposer_tier=prop_tier,
            free_pool=eff_pool,
        ):
            started += 1
    return started


def _tasks_for_shas(repo: str, shas, commits=()) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    batches = []
    for bid in batch_mod.list_batches():
        try:
            b = batch_mod.load(bid)
        except ValueError:
            continue
        if b.repo == repo:
            batches.append(b)
    for sha in shas or ():
        if not sha:
            continue
        exact = ""
        loose = ""
        for b in batches:
            for e in b.entries:
                proof = e.proof if isinstance(e.proof, dict) else {}
                commit = str(proof.get("commit") or "")
                if not commit:
                    continue
                if commit == sha:
                    exact = exact or e.task_id
                elif commit.startswith(sha) or sha.startswith(commit):
                    loose = loose or e.task_id
        tid = exact or loose
        if tid and tid not in seen:
            seen.add(tid)
            out.append(tid)

    prefix = f"fix({repo}):"
    known_ids = {t.id for t in load_queue(repo)} | {
        e.task_id for b in batches for e in b.entries
    }
    for c in commits or ():
        if not isinstance(c, dict):
            continue
        subj = str(c.get("subject") or "").strip()
        if subj.startswith(prefix):
            cand = subj[len(prefix):].strip()
            if cand in known_ids and cand not in seen:
                seen.add(cand)
                out.append(cand)

    # Also resolve `Foreman-Task: <task_id>` trailers from commits on disk (e.g.
    # plan-task commits that have proof=None and clean Conventional Commit subjects).
    missing_shas = [str(s) for s in (shas or ()) if s]
    if missing_shas and known_ids:
        try:
            app_path = Path(_h("_app_root", _default_app_root)(repo))
        except Exception:  # noqa: BLE001
            app_path = None
        if app_path is not None and (app_path / ".git").exists():
            import subprocess
            for sha in missing_shas:
                res = subprocess.run(
                    ["git", "-C", str(app_path), "log", "-1", "--format=%B", sha],
                    capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
                )
                if res.returncode != 0:
                    continue
                for line in res.stdout.splitlines():
                    if line.startswith("Foreman-Task:"):
                        cand = line.partition(":")[2].strip()
                        if cand in known_ids and cand not in seen:
                            seen.add(cand)
                            out.append(cand)
    return out


def _decisions_for_commits(repo: str, commits: list[dict], lineage_id: str) -> tuple[dict, ...]:
    shas = [str(c.get("sha", "")) for c in commits if isinstance(c, dict) and c.get("sha")]
    tids = _tasks_for_shas(repo, shas, commits=commits)
    return auto_answer.decisions_for_landing(repo, task_ids=tids, lineage_id=lineage_id)


def _task_context_for_commits(repo: str, commits: list[dict]) -> tuple[list[str], list[str]]:
    shas = [str(c.get("sha", "")) for c in commits if c.get("sha")]
    tids = _tasks_for_shas(repo, shas, commits=commits)
    by_id = {t.id: t for t in load_queue(repo)}
    summaries_list: list[str] = []
    specs_list: list[str] = []
    for tid in tids:
        t = by_id.get(tid)
        if t is None:
            continue
        summaries_list.append(f"{t.id}: {t.summary}")
        ev = "\n".join(f"  - {x[1]}: {x[2]}" for x in (t.evidence or ()))
        detail = getattr(t, "detail", "") or ""
        specs_list.append(f"Task {t.id}: {t.summary}\n{detail}\n{ev}".strip())
    return summaries_list, specs_list


def _maybe_propagate_landing(rec: landing.Landing | None, active_commits: list[dict]) -> None:
    if rec is None or rec.status != "passed":
        return
    shas = [str(c.get("sha", "")) for c in active_commits if isinstance(c, dict) and c.get("sha")]
    tids = _tasks_for_shas(rec.repo, shas, commits=active_commits)
    if not tids:
        return
    by_id = {t.id: t for t in load_queue(rec.repo)}
    contract_tasks = [
        by_id[tid] for tid in tids
        if tid in by_id and _CONTRACT_RULE_RE.match(str(getattr(by_id[tid], "rule_id", "") or ""))
    ]
    if not contract_tasks:
        return
    siblings = list(_h("_registry", _default_registry)().names())
    now_fn = _h("_now", _default_now)

    def _run() -> None:
        for t in contract_tasks:
            key = patterns.derive_key(t.rule_id, t.summary)
            raw_summary = " ".join((t.summary or "").split())
            if raw_summary and len(raw_summary) <= 100:
                pat_title = raw_summary
            else:
                pat_title = f"Check {t.rule_id} (propagated from {rec.repo})"
            pat = patterns.get_or_create(patterns.Pattern(
                key=key,
                title=pat_title,
                why=getattr(t, "detail", "") or t.summary,
                suggested_change=t.summary,
                contract_clause=t.rule_id,
                source_app=rec.repo,
                source_commit=rec.post or rec.work_tip or "",
                first_seen=now_fn(),
            ))
            with _PROPOSALS_LOCK:
                patterns.propagate(pat, siblings)

    threading.Thread(target=_run, daemon=True).start()


def _enqueue_autoland(
    repo: str,
    repo_path: Path,
    base: str,
    from_branch: str,
    active_commits: list[dict],
    work_tip: str,
    *,
    approve_significant_tip: str = "",
) -> landing.Landing:
    lineage = landing.lineage_for(active_commits)
    record = landing.new_record(
        repo, base, from_branch, landing.ref_sha(repo_path, base),
        active_commits, mode="auto", lineage_id=lineage, work_tip=work_tip,
    )
    _AUTOLAND_WAITING.add(repo)

    def job(_c) -> None:
        with _DISPATCH_LOCK:
            _AUTOLAND_WAITING.discard(repo)
            _LANDING.add(repo)
        try:
            c = _c if _c is not None else _h("safe_client", lambda: None)()
            reg = _h("_registry", _default_registry)()
            prove_fn = _h("prove_run", None)
            entry = reg.apps.get(repo)
            pkg = entry.package if entry is not None else ""
            t_sum, t_spec = _task_context_for_commits(repo, active_commits)
            decs = _decisions_for_commits(repo, active_commits, lineage)
            out = landing.autoland(
                repo,
                repo_path,
                prove_fn,
                release_pkg=pkg,
                client=c,
                model=reg.model,
                reviewer_model=reg.effective_reviewer_model(),
                task_summaries=t_sum,
                task_specs=t_spec,
                decisions=decs,
                approve_significant_tip=approve_significant_tip,
                record=record,
            )
            pcache = _h("_PENDING_CACHE", None)
            if isinstance(pcache, dict):
                pcache["at"] = 0.0
            _maybe_propagate_landing(out, active_commits)
        except Exception as exc:  # noqa: BLE001
            try:
                cur = landing.load(record.id)
                if cur.status == "running":
                    landing.finish(cur, "failed", f"{type(exc).__name__}: {exc}")
            except (OSError, ValueError):
                pass
        finally:
            with _DISPATCH_LOCK:
                _AUTOLAND_WAITING.discard(repo)
                _LANDING.discard(repo)

    _enqueue(("autoland", repo, work_tip, approve_significant_tip), job, needs_service=False, repo=repo)
    return record


def _auto_land_tick(c) -> int:
    import opencode_client
    reg = _h("_registry", _default_registry)()
    if not _paid_quota_allowed(reg, c):
        return 0
    done = 0
    repair_to_start = None

    with _DISPATCH_LOCK:
        busy = _busy_repos()
        active_critiques = _active_critique_repos()
        probes_active = _probe_count() > 0
        latest_landings = landing.latest_by_repo()
        latest_repairs = repair.latest_by_repo()
        for repo in reg.names():
            entry = reg.apps.get(repo)
            if entry is None or not entry.package or not reg.auto_land_for(repo):
                continue
            if (repo in busy or repo in active_critiques
                    or probes_active
                    or _INSTALL_JOB["id"]):
                continue
            try:
                base, from_branch, commits = landing.preconditions(repo, entry.path)
                active = landing.active_pending_commits(repo, entry.path, commits)
                if not active:
                    continue
                work_tip = landing.ref_sha(entry.path, landing.WORK_BRANCH, short=True)
            except (Refusal, OSError):
                continue

            latest = latest_landings.get(repo)
            if latest is not None and latest.work_tip == work_tip:
                if latest.status in ("running", "passed", "held", "exhausted",
                                     "infra_failed", "discarded"):
                    continue
                if latest.status == "failed":
                    if (latest.note or "").startswith("interrupted:"):
                        landing.finish(
                            latest, "infra_failed", latest.note,
                            gate=latest.gate, tier=latest.tier,
                            bundle=latest.bundle, review_id=latest.review_id,
                            findings=latest.findings,
                        )
                        done += 1
                        continue
                    last_rep = latest_repairs.get(repo)
                    if last_rep is not None and last_rep.landing == latest.id:
                        if last_rep.status in ("running", "parked"):
                            continue
                        landing.finish(
                            latest, "exhausted",
                            f"{latest.note} (repair left branch unchanged)",
                            gate=latest.gate, tier=latest.tier,
                            bundle=latest.bundle, review_id=latest.review_id,
                            findings=latest.findings,
                        )
                        done += 1
                        continue
                    if (repair.repairable(latest)
                            and landing.repairs_used(repo, latest.lineage_id)
                            < landing.MAX_AUTOLAND_REPAIRS):
                        if (_session_count() < reg.max_concurrent
                                and repair_to_start is None):
                            _REPAIR_STARTING.add(repo)
                            repair_to_start = (repo, entry.path, latest)
                        continue
                    landing.finish(
                        latest, "exhausted", latest.note,
                        gate=latest.gate, tier=latest.tier,
                        bundle=latest.bundle, review_id=latest.review_id,
                        findings=latest.findings,
                    )
                    done += 1
                    continue

            _enqueue_autoland(repo, entry.path, base, from_branch, active, work_tip)
            done += 1

    if repair_to_start is not None:
        r_repo, r_path, r_latest = repair_to_start
        try:
            repair.start(r_repo, r_path, r_latest, c, reg.model,
                         repair.REPAIR_PERMISSIONS)
            done += 1
        except Refusal as exc:
            print(f"foreman: cannot start repair for {r_repo}: {exc}")
        except (opencode_client.ServiceError,
                opencode_client.ServiceUnavailable, OSError, ValueError):
            pass
        finally:
            with _DISPATCH_LOCK:
                _REPAIR_STARTING.discard(r_repo)
    return done


def _start_next(batch_id: str, c) -> bool:
    b = batch_mod.load(batch_id)
    app_root_fn = _h("app_root", _default_app_root)
    while True:
        nxt = next((e for e in b.entries if e.status in ("queued", "starting")), None)
        if nxt is None:
            return False
        if any(e.task_id != nxt.task_id
               and e.status in _LIVE_ENTRY_STATES
               for e in b.entries):
            return False
        task = next((t for t in load_queue(b.repo) if t.id == nxt.task_id), None)
        if task is not None and task.status in TERMINAL:
            b = dispatch.fail_entry(
                batch_id, nxt.task_id,
                f"task is {task.status} in the queue; not started")
            continue
        reg = _h("_registry", _default_registry)()
        claimed = False
        with _DISPATCH_LOCK:
            if nxt.status != "starting" and _other_work_busy_on_repo(b.repo, exclude_batch_id=batch_id):
                return False
            excl_repos = {b.repo} if nxt.status == "starting" else set()
            if _session_count(exclude=excl_repos) >= reg.max_concurrent:
                return False
            if nxt.status != "starting":
                _DISPATCH_STARTING.add(b.repo)
                claimed = True
        try:
            is_auto = (getattr(b, "origin", "") == "autopilot")
            ap_mode, _, _, _ = _current_ap_mode(reg, c) if is_auto else ("full", "manual", None, None)
            if is_auto and ap_mode == "paused":
                return False
            free_only = is_auto and (ap_mode == "free_only")
            tried_free = tuple(getattr(nxt, "tried_free", ()) or ())
            failovers = int(getattr(nxt, "failover_count", 0) or 0)
            eff_pool = model_pool.effective_free_pool(reg)
            if failovers >= model_pool.MAX_FREE_FAILOVERS:
                if free_only:
                    if nxt.note != "waiting for paid quota (free retries exhausted)":
                        dispatch._set_if(batch_id, nxt.task_id, "queued",
                                         note="waiting for paid quota (free retries exhausted)")
                    return False
                chosen_model, chosen_tier = reg.model, "paid"
            else:
                chosen_model, chosen_tier = model_pool.select_dispatch_model(
                    reg, b.repo, task, free_only=free_only, exclude=tried_free,
                )
                if chosen_model is None:
                    if nxt.note != "waiting for free model or paid quota":
                        dispatch._set_if(batch_id, nxt.task_id, "queued",
                                         note="waiting for free model or paid quota")
                    return False
            try:
                dispatch.start_entry(
                    batch_id, nxt.task_id, c, app_root_fn(b.repo),
                    model=chosen_model,
                    model_tier=chosen_tier,
                    free_pool=eff_pool,
                    paid_fallback=None if free_only else (reg.model if chosen_tier == "free" else None),
                )
            except ValueError as exc:
                dispatch.fail_entry(batch_id, nxt.task_id, str(exc))
                return False
            return True
        finally:
            if claimed:
                with _DISPATCH_LOCK:
                    _DISPATCH_STARTING.discard(b.repo)


def _proposal_approved_by(repo: str, task) -> str:
    fid = str(getattr(task, "finding_id", "") or "")
    tid = str(getattr(task, "id", "") or "")
    for p in proposals.load(repo):
        if (fid and p.id == fid) or (tid and p.task_id == tid):
            return "autopilot" if getattr(p, "approved_by", "") == "autopilot" else "manual"
    return "manual"


def _auto_dispatch(c) -> int:
    reg = _h("_registry", _default_registry)()
    now_fn = _h("_now", _default_now)
    started = None
    started_free_only = False
    ap_mode, _, ap_cfg, _ = _current_ap_mode(reg, c)
    eff_pool = model_pool.effective_free_pool(reg)
    has_free = model_pool.has_available_free(eff_pool)
    with _DISPATCH_LOCK:
        busy = _busy_repos(include_waiting_autopilot=True)
        if _session_count() >= reg.max_concurrent:
            return 0
        for repo in reg.names():
            if repo in busy:
                continue
            tasks = [t for t in load_queue(repo)
                     if t.status == "pending"
                     and t.rule_id == proposals.PROPOSAL_RULE]
            manual_runnable = []
            auto_runnable = []
            for t in tasks:
                if t.attempts >= 3:
                    advance(repo, t.id, "blocked")
                    continue
                if _proposal_approved_by(repo, t) == "autopilot":
                    auto_runnable.append(t)
                else:
                    manual_runnable.append(t)
            if manual_runnable:
                b = batch_mod.new_batch(repo, [t.id for t in manual_runnable], now_fn(), origin="manual")
                batch_mod.save(b)
                started = (b.id, manual_runnable[0].id, reg.path(repo), repo, manual_runnable[0])
                break
            if auto_runnable and ap_mode != "paused":
                if ap_mode == "full":
                    b = batch_mod.new_batch(repo, [t.id for t in auto_runnable], now_fn(), origin="autopilot")
                    batch_mod.save(b)
                    started = (b.id, auto_runnable[0].id, reg.path(repo), repo, auto_runnable[0])
                    break
                if ap_mode == "free_only" and has_free:
                    small_auto = [
                        t for t in auto_runnable
                        if model_pool.is_small_task(repo, t)
                        and not model_pool.has_failed_free_attempt(repo, t.id)
                    ]
                    if small_auto:
                        b = batch_mod.new_batch(repo, [t.id for t in small_auto], now_fn(), origin="autopilot")
                        batch_mod.save(b)
                        started = (b.id, small_auto[0].id, reg.path(repo), repo, small_auto[0])
                        started_free_only = True
                        break
        if started is None and ap_cfg is not None and ap_cfg.dispatch_bugs:
            if ap_mode == "full":
                picked = autopilot.pick_bug_task(reg, busy)
                if picked is not None:
                    b_repo, b_task = picked
                    b = batch_mod.new_batch(b_repo, [b_task.id], now_fn(), origin="autopilot")
                    batch_mod.save(b)
                    started = (b.id, b_task.id, reg.path(b_repo), b_repo, b_task)
            elif ap_mode == "free_only" and has_free:
                picked = autopilot.pick_small_bug_task(reg, busy)
                if picked is not None:
                    b_repo, b_task = picked
                    b = batch_mod.new_batch(b_repo, [b_task.id], now_fn(), origin="autopilot")
                    batch_mod.save(b)
                    started = (b.id, b_task.id, reg.path(b_repo), b_repo, b_task)
                    started_free_only = True
    if started is None:
        return 0
    batch_id, task_id, repo_path, repo_name, task_obj = started
    chosen_model, chosen_tier = model_pool.select_dispatch_model(
        reg, repo_name, task_obj, free_only=started_free_only,
    )
    if chosen_model is None and chosen_tier == "exhausted":
        dispatch._set(batch_mod.load(batch_id), task_id,
                      note="waiting for free model or paid quota")
        return 0
    dispatch.start_entry(
        batch_id, task_id, c, repo_path,
        model=chosen_model,
        model_tier=chosen_tier,
        free_pool=eff_pool,
        paid_fallback=None if started_free_only else (reg.model if chosen_tier == "free" else None),
    )
    return 1


def _autopilot_tick(c) -> int:
    if c is None:
        return 0
    reg = _h("_registry", _default_registry)()
    mode, _, cfg, _ = _current_ap_mode(reg, c)
    if cfg is None or mode == "paused":
        return 0

    st = autopilot.load_state()
    done = 0

    # Stage 0: Daily artifact retention pruning (non-blocking, never touches target repos)
    if autopilot.prune_due(st):
        try:
            import pruning
            pruning.prune_artifacts()
            st = autopilot.update_state(lambda s: s.__setitem__("last_prune", autopilot._stamp()))
        except OSError:
            pass

    # Stage 1: Scheduled budget proposal triage (full shift only)
    if mode == "full" and cfg.schedule_budget and not budget.is_running() and _probe_count() == 0:
        bcfg = budget.load_config()
        if autopilot.budget_due(bcfg, st):
            try:
                budget.run_once(reg, guard=lambda: _probe_count() > 0)
                period_key = autopilot.budget_period_key(bcfg)
                st = autopilot.update_state(lambda s: s.__setitem__("last_budget_period", period_key))
                done += 1
            except (ValueError, OSError):
                pass

    # Stage 3: Idle critique + idle emulator-5554 bug-hunt (strictly never physical handset)
    if _INSTALL_JOB["id"] or _probe_count() > 0:
        return done
    with _DISPATCH_LOCK:
        if _session_count() >= reg.max_concurrent:
            return done
        critiques = _critiques_or_warn()
        busy = _busy_repos(include_waiting_autopilot=True) | {
            cr.repo for cr in critiques if cr.status in ("queued", "running", "parked")
        }

    latest_bundle_fn = _h("_latest_bundle", lambda _r: None)
    scan_all = getattr(latest_bundle_fn, "all_bundles", None)
    latest_bundles = scan_all() if callable(scan_all) else None
    crit_cand = autopilot.pick_critique_candidate(
        reg, busy, st, latest_bundle_fn=latest_bundle_fn,
        critiques=critiques, latest_bundles=latest_bundles,
    )
    if crit_cand is not None:
        import opencode_client
        c_repo, rid, bnd = crit_cand
        with _DISPATCH_LOCK:
            if (_session_count() >= reg.max_concurrent
                    or c_repo in _busy_repos(include_waiting_autopilot=True)
                    or c_repo in {
                        cr.repo for cr in _critiques_or_warn()
                        if cr.status in ("queued", "running", "parked")
                    }
                    or probe.active_for(c_repo) is not None):
                return done
            _CRITIQUE_STARTING.add(c_repo)
        try:
            routes: dict[str, int] = {}
            for s in bnd.shots:
                routes[s.route] = routes.get(s.route, 0) + 1
            allow_paid = (mode == "full")
            crit_ref, crit_tier = model_pool.resolve_for_role(
                reg, "critique", allow_paid_fallback=allow_paid,
            )
            if crit_ref is not None or crit_tier != "exhausted":
                tried_free: set[str] = set()
                while True:
                    try:
                        critique.start(
                            c_repo, reg.path(c_repo), rid, [s.name for s in bnd.shots],
                            routes, c, crit_ref, critique.CRITIQUE_PERMISSIONS(reg.path(c_repo)),
                            model_tier=crit_tier, origin="autopilot",
                            tried_free=tuple(sorted(tried_free)),
                            failover_count=len(tried_free),
                        )
                        return done + 1
                    except opencode_client.ServiceError as exc:
                        kind = model_pool.classify_error(str(exc))
                        if crit_tier == "free" and model_pool.is_failover_error(kind):
                            key = registry.format_model(crit_ref)
                            if key:
                                tried_free.add(key)
                            nxt, nxt_tier = model_pool.resolve_for_role(
                                reg, "critique", allow_paid_fallback=allow_paid, exclude=tried_free,
                            )
                            if nxt is not None and registry.format_model(nxt) != key:
                                crit_ref, crit_tier = nxt, nxt_tier
                                continue
                        return done
                    except (opencode_client.ServiceUnavailable, OSError, ValueError):
                        return done
        finally:
            with _DISPATCH_LOCK:
                _CRITIQUE_STARTING.discard(c_repo)

    if mode != "full" or not cfg.hunt_enabled:
        return done
    import emu_gate
    import emulator
    if emu_gate.emulator_busy(emulator.EMU_SERIAL):
        return done
    hunt_repo = autopilot.pick_hunt_candidate(reg, busy, st, cfg)
    if hunt_repo is None:
        return done
    with _DISPATCH_LOCK:
        if (_session_count() >= reg.max_concurrent
                or hunt_repo in _HUNT_STARTING
                or hunt_repo in _busy_repos()):
            return done
        _HUNT_STARTING.add(hunt_repo)

    now_fn = _h("_now", _default_now)

    def _run_hunt() -> None:
        import opencode_client
        stamp = now_fn()
        try:
            with _PROBE_LOCK:
                if _INSTALL_JOB["id"] or _probe_count() > 0:
                    return
                try:
                    lease_cm = emu_gate.acquire_emulator_lease(
                        emulator.EMU_SERIAL, f"hunt:{hunt_repo}", blocking=False
                    )
                    lease_cm.__enter__()
                except BlockingIOError:
                    return
                try:
                    cur_reg = _h("_registry", _default_registry)()
                    entry = cur_reg.apps.get(hunt_repo)
                    if entry is None or not entry.package:
                        return
                    serial = emulator.EMU_SERIAL
                    pkg = registry.debug_package(entry.package)
                    # Record attempt timestamp only (not last_hunt_sha!) so failed
                    # preflights back off without locking out the SHA before a probe passes.
                    autopilot.update_state(
                        lambda s: s.setdefault("last_hunt", {}).__setitem__(hunt_repo, stamp)
                    )
                    preflight_fn = _h("probe_preflight", None)
                    pf = preflight_fn(hunt_repo, entry.path, pkg, serial)
                    if not pf.ok:
                        return
                    cli = _h("safe_client", lambda: None)()
                    if cli is None:
                        return
                    probe.start(
                        hunt_repo, serial, cli, cur_reg.model,
                        probe.new_run_dir(hunt_repo), entry.path, pkg, pf.build_sha,
                    )
                finally:
                    lease_cm.__exit__(None, None, None)
        except (DeviceRefusal, opencode_client.ServiceError,
                opencode_client.ServiceUnavailable, OSError, ValueError):
            pass
        finally:
            with _DISPATCH_LOCK:
                _HUNT_STARTING.discard(hunt_repo)

    try:
        threading.Thread(target=_run_hunt, daemon=True).start()
    except Exception:
        with _DISPATCH_LOCK:
            _HUNT_STARTING.discard(hunt_repo)
        raise
    return done + 1


# --- Background queues & loops ---

def _repo_worker_lock(repo: str) -> threading.Lock:
    with _REPO_WORKER_LOCKS_GUARD:
        lock = _REPO_WORKER_LOCKS.get(repo)
        if lock is None:
            lock = threading.Lock()
            _REPO_WORKER_LOCKS[repo] = lock
        return lock


def _infer_repo_from_key(key) -> str:
    if isinstance(key, tuple) and len(key) >= 2 and key[0] in ("autoland", "prove"):
        return str(key[1] or "")
    return ""


def _max_prover_workers() -> int:
    try:
        reg = _h("_registry", _default_registry)()
        return max(2, int(getattr(reg, "max_concurrent", 2) or 2))
    except (OSError, ValueError, TypeError):
        return 2


def _enqueue(key, job, needs_service=False, repo: str = "") -> None:
    resolved_repo = str(repo or "") or _infer_repo_from_key(key)
    with _PROVE_LOCK:
        if key not in _PROVE_QUEUED:
            _PROVE_QUEUED.add(key)
            if resolved_repo:
                _PROVE_REPOS[key] = resolved_repo
            _PROVE_QUEUE.put((key, job, needs_service))


def _enqueue_prove(batch_id: str, task_id: str) -> None:
    app_root_fn = _h("app_root", _default_app_root)
    prove_fn = _h("prove_run", None)
    try:
        repo = batch_mod.load(batch_id).repo
    except (OSError, ValueError):
        repo = ""

    def job(c) -> None:
        b = batch_mod.load(batch_id)
        dispatch.prove_entry(batch_id, task_id, c, prove_fn, app_root_fn(b.repo))

    _enqueue((batch_id, task_id), job, needs_service=True, repo=repo)


def _prove_loop() -> None:
    max_workers = _max_prover_workers()
    q = _PROVE_QUEUE
    sched_lock = threading.Lock()
    running_repos: set[str] = set()
    deferred: dict[str, deque] = {}
    stop_holder: list[BaseException] = []
    shutting_down = False
    sentinel = object()

    def _run_one(key, job, needs_service: bool, repo: str, pool: ThreadPoolExecutor) -> None:
        dropped: list = []
        nxt = None
        try:
            c = _h("safe_client", lambda: None)() if needs_service else None
            if needs_service and c is None:
                return
            if repo:
                with _repo_worker_lock(repo):
                    job(c)
            else:
                job(c)
        except Exception:                                 # noqa: BLE001
            traceback.print_exc()
        except BaseException as exc:
            with sched_lock:
                if not stop_holder:
                    stop_holder.append(exc)
            q.put(sentinel)
        finally:
            with _PROVE_LOCK:
                _PROVE_QUEUED.discard(key)
                _PROVE_REPOS.pop(key, None)
            if repo:
                with sched_lock:
                    if shutting_down or stop_holder:
                        dq = deferred.pop(repo, None)
                        if dq:
                            dropped.extend(dq)
                        running_repos.discard(repo)
                    else:
                        dq = deferred.get(repo)
                        if dq:
                            nxt = dq.popleft()
                            if not dq:
                                deferred.pop(repo, None)
                        else:
                            running_repos.discard(repo)
        if dropped:
            with _PROVE_LOCK:
                for dkey, _, _ in dropped:
                    _PROVE_QUEUED.discard(dkey)
                    _PROVE_REPOS.pop(dkey, None)
        if nxt is not None:
            try:
                pool.submit(_run_one, nxt[0], nxt[1], nxt[2], repo, pool)
            except RuntimeError:
                with _PROVE_LOCK:
                    _PROVE_QUEUED.discard(nxt[0])
                    _PROVE_REPOS.pop(nxt[0], None)
                with sched_lock:
                    running_repos.discard(repo)

    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="foreman-prover") as pool:
        try:
            while True:
                item = q.get()
                if item is sentinel:
                    break
                with sched_lock:
                    if stop_holder:
                        break
                key, job, needs_service = item
                with _PROVE_LOCK:
                    repo = _PROVE_REPOS.get(key, "")
                if not repo:
                    repo = _infer_repo_from_key(key)
                if repo:
                    with sched_lock:
                        if repo in running_repos:
                            deferred.setdefault(repo, deque()).append((key, job, needs_service))
                            continue
                        running_repos.add(repo)
                pool.submit(_run_one, key, job, needs_service, repo, pool)
        finally:
            with sched_lock:
                shutting_down = True
    if stop_holder:
        raise stop_holder[0]


def _maybe_sync_free_pool() -> None:
    global _LAST_FREE_POOL_SYNC
    now = time.monotonic()
    if _LAST_FREE_POOL_SYNC > 0 and (now - _LAST_FREE_POOL_SYNC) < _FREE_POOL_SYNC_INTERVAL_S:
        return
    c = _h("safe_client", lambda: None)()
    if c is None:
        return
    try:
        reg = _h("_registry", _default_registry)()
        if reg.free_pool_mode == "auto":
            model_pool.sync_discovered_pool(c.models(), providers=reg.free_pool_providers)
        _LAST_FREE_POOL_SYNC = now
    except Exception:                                     # noqa: BLE001
        pass


def _poll_loop() -> None:
    while True:
        try:
            _maybe_sync_free_pool()
            _h("tick", tick)()
        except Exception:                                 # noqa: BLE001
            traceback.print_exc()
        time.sleep(2)


# --- Startup reconciliation ---

def startup_landings() -> int:
    try:
        return landing.reconcile_interrupted(_h("_registry", _default_registry)().path)
    except (Refusal, OSError, ValueError) as exc:
        print(f"foreman: cannot reconcile landings: {exc}")
        return 0


def startup_auto_answers() -> int:
    try:
        return auto_answer.reconcile_interrupted()
    except (OSError, ValueError) as exc:
        print(f"foreman: cannot reconcile auto-answers: {exc}")
        return 0


def startup_installs() -> int:
    try:
        return install.reconcile_interrupted()
    except (OSError, ValueError) as exc:
        print(f"foreman: cannot reconcile installs: {exc}")
        return 0


def startup_critique_reviews() -> int:
    try:
        return critique_review.reconcile_interrupted()
    except (OSError, ValueError) as exc:
        print(f"foreman: cannot reconcile critique reviews: {exc}")
        return 0


def startup_budgets() -> int:
    try:
        return budget.reconcile_interrupted()
    except (OSError, ValueError) as exc:
        print(f"foreman: cannot reconcile budget runs: {exc}")
        return 0


def startup_factory_runs() -> int:
    try:
        return factory.reconcile_interrupted()
    except (OSError, ValueError) as exc:
        print(f"foreman: cannot reconcile factory runs: {exc}")
        return 0


def startup_worktrees() -> int:
    """Prune stale worktree refs and remove orphaned managed worktrees."""
    try:
        reg = _h("_registry", _default_registry)()
    except ValueError as exc:
        print(f"foreman: cannot read registry for worktree cleanup: {exc}")
        return 0
    active_repos = set(_busy_repos(include_waiting_autopilot=True))
    removed = 0
    for repo in reg.names():
        try:
            repo_path = reg.path(repo)
        except (ValueError, KeyError, OSError):
            continue
        if not (repo_path / ".git").exists():
            continue
        prune_worktrees(repo_path)
        if repo in active_repos:
            continue
        wt = worktree_path(repo)
        if not wt.exists():
            continue
        lock = RepoLock(repo, blocking=False)
        try:
            lock.__enter__()
        except BlockingIOError:
            continue
        try:
            cleanup_worktree(repo, repo_path)
            removed += 1
        except (Refusal, OSError):
            continue
        finally:
            lock.__exit__(None, None, None)
    return removed


def startup_reconcile(c, *, prune: bool = True) -> int:
    import opencode_client

    try:
        reg = registry.load()
    except ValueError as exc:
        print(f"foreman: cannot read the registry {registry.CONFIG_PATH}: {exc}")
        return 0

    def path_for(repo: str) -> Path:
        try:
            return reg.path(repo)
        except ValueError:
            return Path(repo)

    if c is None:
        try:
            touched = dispatch.reconcile_stranded(path_for=path_for)
        except ValueError as exc:
            print(f"foreman: reconcile incomplete: {exc}")
            return 0
    else:
        try:
            touched = dispatch.reconcile(c, path_for=path_for)
        except opencode_client.ServiceUnavailable:
            return 0
        except ValueError as exc:
            print(f"foreman: reconcile incomplete: {exc}")
            return 0
    if prune:
        startup_worktrees()
    return touched


def startup_reconcile_all(c) -> dict[str, int]:
    """Run all startup reconcilers and return per-subsystem counts."""
    reconcile_fn = _h("startup_reconcile", startup_reconcile)
    batches = (
        reconcile_fn(c, prune=False)
        if reconcile_fn is startup_reconcile
        else reconcile_fn(c)
    )
    return {
        "landings": _h("startup_landings", startup_landings)(),
        "auto_answers": _h("startup_auto_answers", startup_auto_answers)(),
        "installs": _h("startup_installs", startup_installs)(),
        "critique_reviews": _h("startup_critique_reviews", startup_critique_reviews)(),
        "budgets": _h("startup_budgets", startup_budgets)(),
        "factory_runs": _h("startup_factory_runs", startup_factory_runs)(),
        "batches": batches,
        "worktrees": _h("startup_worktrees", startup_worktrees)(),
    }
