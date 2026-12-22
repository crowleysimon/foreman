"""Thin HTTP adapter over bundle/diff/decisions/review.

No business logic lives here. Localhost and same-origin only, following the
rule superpowers-kanban already applies to its own server.
"""
from __future__ import annotations

import dataclasses
import json
import mimetypes
import queue
import re
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer as _StdThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import subprocess
import sys
import threading

import sweepbridge  # noqa: F401  first: it is what puts sweep on sys.path
import appstate
import batch as batch_mod
import critique
import critique_review
import dispatch
import factory
import install
import landing
import patterns
import plans
import pricing
import probe
import proposals
import registry
import repair
import auto_answer
import autopilot
import budget
import fieldnotes
import model_pool
import quota
import summaries
import usage
from bundle import RunBundle, read_bundle, read_bundle_meta, shot_id
from decisions import DecisionStore, make_decision
from device import DeviceError, Refusal as DeviceRefusal
from diff import diff_bundles
from fixqueue import (
    approve_proposal,
    provenance_source,
    queue_rows,
    sync_repo,
)
from runner import Refusal
from sweepbridge import STATUSES, TERMINAL, advance, load_queue, Finding, Evidence
from review import ReviewSession
from reviewfindings import findings_from_confirmations

STATIC = Path(__file__).resolve().parent / "static"
_RUN_RE = re.compile(r"^/api/runs/([A-Za-z0-9._-]+)$")
_SHOT_RE = re.compile(r"^/api/runs/([A-Za-z0-9._-]+)/shots/([A-Za-z0-9._-]+\.png)$")
_DEC_RE = re.compile(r"^/api/runs/([A-Za-z0-9._-]+)/decisions$")
_BATCH_RE = re.compile(r"^/api/batches/([A-Za-z0-9._-]+)$")
_BATCH_DIFF_RE = re.compile(r"^/api/batches/([A-Za-z0-9._-]+)/diff$")
_ABORT_RE = re.compile(
    r"^/api/batches/([A-Za-z0-9._-]+)/entries/([^/]+)/abort$")
_LIVE_RE = re.compile(
    r"^/api/batches/([A-Za-z0-9._-]+)/entries/([^/]+)/live$")
_ANSWER_RE = re.compile(
    r"^/api/batches/([A-Za-z0-9._-]+)/entries/([^/]+)/answer$")
_CRITIQUE_LIVE_RE = re.compile(r"^/api/critiques/([A-Za-z0-9._-]+)/live$")
_CRITIQUE_ANSWER_RE = re.compile(r"^/api/critiques/([A-Za-z0-9._-]+)/answer$")
_PROBE_LIVE_RE = re.compile(r"^/api/probes/([A-Za-z0-9._-]+)/live$")
_PROBE_ANSWER_RE = re.compile(r"^/api/probes/([A-Za-z0-9._-]+)/answer$")
_REPAIR_LIVE_RE = re.compile(r"^/api/repairs/([A-Za-z0-9._-]+)/live$")
_REPAIR_ANSWER_RE = re.compile(r"^/api/repairs/([A-Za-z0-9._-]+)/answer$")
_PROPOSAL_ACTION_RE = re.compile(r"^/api/proposals/([^/]+)/(approve|deny|promote)$")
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
_CONTRACT_RULE_RE = re.compile(r"^s\d+-")
_SAFE = re.compile(r"^[A-Za-z0-9._-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{4,40}$")

_LOCAL_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})

# Two dispatch POSTs can both pass the per-repo guard before either saves its
# record; this lock makes the check and the save one step. It is not held
# while a session starts -- starting is the poll tick's job.
# Tests replace this with an explicit map (often `{}`) so a Plans route test
# never walks the real foreman/family trees. `None` means the production
# default from plans._pseudo_apps().
import orchestrator
from orchestrator import (
    MAX_AUTO_APPROVE_PER_TICK,
    _ACTIVE_PROBE_SERIALS,
    _AUTO_ANSWER_ACTIVE,
    _AUTO_ANSWER_LOCK,
    _AUTOLAND_WAITING,
    _CRITIQUE_REVIEW_ACTIVE,
    _CRITIQUE_REVIEW_LOCK,
    _DEVICE_LOCK,
    _DISPATCH_LOCK,
    _HAND_PROVE_WAITING,
    _HUNT_STARTING,
    _INSTALL_JOB,
    _LANDING,
    _LIVE_ENTRY_STATES,
    _PROBE_LOCK,
    _PROPOSALS_LOCK,
    _PROVE_QUEUE,
    _PROVE_QUEUED,
    _REPAIR_STARTING,
    _action_busy_reason,
    _active_batch_repos,
    _auto_answer_tick,
    _auto_approve_reviewed_critiques,
    _auto_dispatch,
    _auto_land_tick,
    _autopilot_tick,
    _busy_repos,
    _critique_count,
    _current_ap_mode,
    _decisions_for_commits,
    _enqueue,
    _enqueue_autoland,
    _enqueue_prove,
    _is_waiting_autopilot_batch,
    _live_batch_repos,
    _live_form_id,
    _maybe_propagate_landing,
    _maybe_sync_free_pool,
    _other_work_busy_on_repo,
    _paid_quota_allowed,
    _poll_loop,
    _probe_count,
    _probe_serial_in_use,
    _probes_active,
    _proposal_approved_by,
    _prove_loop,
    _queued_batch_repos,
    _repair_count,
    _repair_repos,
    _repo_busy_reason,
    _resume_queued_critiques,
    _session_count,
    _spawn_auto_answer,
    _spawn_critique_review,
    _start_next,
    _task_context_for_commits,
    _task_spec_for_id,
    _tasks_for_shas,
    startup_auto_answers,
    startup_critique_reviews,
    startup_installs,
    startup_landings,
    startup_reconcile,
    startup_reconcile_all,
    tick,
)

PLANS_PSEUDO_APPS: dict[str, Path] | None = None
_DEVICE_CACHE = {"at": 0.0, "value": False}
_PROBE_SERIAL = ""
_SUMMARY_LOCK = threading.Lock()
_MODEL_LOCK = threading.Lock()

# A task can be dispatched again while it is pending or in_progress: an abort
# and a transient session failure both leave it in_progress, and the UI's
# "Run again" exists exactly for that. Derived from sweep's own vocabulary.
_RERUNNABLE = frozenset(s for s in STATUSES if s not in TERMINAL)


def _host_is_local(host_header: str) -> bool:
    """True when the Host header names localhost (with or without port)."""
    host = host_header.strip()
    if not host:
        return True  # absent Host is accepted (non-browser client)
    if host.startswith("["):
        hostname = host.split("]", 1)[0] + "]"
    elif ":" in host:
        hostname = host.rsplit(":", 1)[0]
    else:
        hostname = host
    return hostname.lower() in _LOCAL_HOSTNAMES


def _origin_is_local(origin_header: str) -> bool:
    """True when the Origin header absent (non-browser) or names localhost."""
    if not origin_header:
        return True
    return (urlparse(origin_header).hostname or "").lower() in _LOCAL_HOSTNAMES


def _run_ids() -> list[str]:
    if not appstate.RUNS_DIR.is_dir():
        return []
    return sorted(p.name for p in appstate.RUNS_DIR.iterdir() if p.is_dir())


def _registry():
    import registry
    return registry.load()


def _model_catalog(models: list[dict]) -> list[dict]:
    """Active, tool-capable models grouped by provider for the picker.

    Tool capability is a requirement, not a preference: a session on a model
    without it cannot ask a question or run a fix, so such models are not
    offered. A missing status is tolerated for older service payloads.
    """
    grouped: dict[str, dict[str, dict]] = {}
    for m in models:
        if m.get("status") not in (None, "active"):
            continue
        if m.get("enabled") is False:
            continue
        if not (m.get("capabilities") or {}).get("tools"):
            continue
        provider = str(m.get("providerID") or "")
        model_id = str(m.get("modelID") or m.get("id") or "")
        if not provider or not model_id:
            continue
        variants = []
        for v in m.get("variants") or []:
            vid = str(v.get("id") or "") if isinstance(v, dict) else str(v or "")
            if vid and vid not in variants:
                variants.append(vid)
        grouped.setdefault(provider, {})[model_id] = {
            "id": model_id,
            "name": str(m.get("name") or model_id),
            "variants": variants,
        }
    return [
        {"id": provider,
         "models": sorted(by_id.values(),
                          key=lambda m: (m["name"].lower(), m["id"]))}
        for provider, by_id in sorted(grouped.items())
    ]


def _model_row(models: list[dict], ref: dict) -> dict | None:
    """The catalog row a `provider/model` ref names, or None."""
    provider = str(ref.get("providerID") or "")
    model_id = str(ref.get("id") or "")
    for m in models:
        if (str(m.get("providerID") or "") == provider
                and str(m.get("modelID") or m.get("id") or "") == model_id):
            return m
    return None


def _model_variants(row: dict) -> set[str]:
    return {
        str(v.get("id") or "") if isinstance(v, dict) else str(v or "")
        for v in row.get("variants") or []
    }


def app_root(repo: str) -> Path:
    """Where the app named `repo` lives, per the registry."""
    return _registry().path(repo)


def client():
    from opencode_client import Client, discover
    return Client(discover())


def safe_client():
    """The client, or None when discovery cannot produce one at all.

    A machine that has never run OpenCode has no service registration, and a
    truncated one raises ValueError; neither is a reason to kill the server.
    """
    import opencode_client
    try:
        return client()
    except (opencode_client.ServiceUnavailable, opencode_client.ServiceError,
            OSError, ValueError):
        return None


def prove_run(command, repo_path):
    from runner import run_gradle
    with landing.GRADLE_LOCK:
        return run_gradle(command, repo_path)


def web_url() -> str:
    """The OpenCode web UI base, for the answer link."""
    try:
        return client().service.url
    except Exception:                                     # noqa: BLE001
        return ""


def _service_up() -> bool:
    """One health probe, the same answer /api/status has always given."""
    import opencode_client
    try:
        client().info()
        return True
    except (opencode_client.ServiceUnavailable, opencode_client.ServiceError,
            OSError, ValueError):
        return False


def ensure_service() -> bool:
    """One start attempt, then a re-check. Never leaves the user guessing.

    A machine that has never run OpenCode has no service registration at all,
    so the probe can raise FileNotFoundError (OSError) or a JSON ValueError
    from discovery as well as ServiceUnavailable; every one of those means
    "down", not "crash".
    """
    import opencode_client
    down = (opencode_client.ServiceUnavailable, opencode_client.ServiceError,
            OSError, ValueError)
    try:
        client().info()
        return True
    except down:
        try:
            subprocess.run(["opencode", "service", "start"], capture_output=True)
        except OSError:
            pass        # no CLI on this machine; the re-check below still runs
        try:
            client().info()
            return True
        except down:
            return False














# The entry states that own a session. `queued` is deliberately absent: a
# queued-only batch waits for a session slot, so it must neither light the
# Runs badge as running nor take a concurrency slot before it starts.






def _runs_dir() -> Path:
    """The run-bundle store the Review screen reads. Read at call time: tests
    patch appstate.RUNS_DIR."""
    return appstate.RUNS_DIR


def _bundles() -> list[tuple[str, RunBundle]]:
    """Every readable run bundle in run-id order.

    The one scan behind /api/runs and the Proposals capture flags. A bundle
    that is corrupt or physically unreadable -- bad JSON, a permission-denied
    or vanished artifact, an unreadable keys.ndjson -- is skipped, never
    fatal, the way critique.load_all and probe.load_all skip one bad record.
    """
    out = []
    for rid in _run_ids():
        try:
            b = read_bundle(_runs_dir() / rid)
        except (ValueError, OSError):
            continue
        out.append((rid, b))
    return out


_BAD_CRITIQUES_WARNED: set[str] = set()


def _critiques_or_warn() -> list:
    """Every readable critique; an unreadable record is skipped once, loudly.

    A periodic loop must not die on one corrupt file, and one corrupt file
    must not 500 the Proposals tab; critique.load keeps the strict-read
    contract for any caller that asks for a specific record.
    """
    good, bad = critique.load_all()
    for cid in bad:
        if cid not in _BAD_CRITIQUES_WARNED:
            _BAD_CRITIQUES_WARNED.add(cid)
            print(f"foreman: skipping unreadable critique {cid}", file=sys.stderr)
    return good


_BAD_PROBES_WARNED: set[str] = set()


def _probes_or_warn() -> list:
    """Every readable probe; an unreadable record is skipped once, loudly.

    Same contract as _critiques_or_warn: one corrupt record must neither 500
    the queue's probe status nor stall the poll tick.
    """
    good, bad = probe.load_all()
    for pid in bad:
        if pid not in _BAD_PROBES_WARNED:
            _BAD_PROBES_WARNED.add(pid)
            print(f"foreman: skipping unreadable probe {pid}", file=sys.stderr)
    return good


_BAD_REPAIRS_WARNED: set[str] = set()


def _repairs_or_warn() -> list:
    """Every readable repair; an unreadable record is skipped once, loudly.

    Same contract as _critiques_or_warn: one corrupt record must neither 500
    the Landing page nor stall the poll tick.
    """
    good, bad = repair.load_all()
    for rid in bad:
        if rid not in _BAD_REPAIRS_WARNED:
            _BAD_REPAIRS_WARNED.add(rid)
            print(f"foreman: skipping unreadable repair {rid}", file=sys.stderr)
    return good


def _proposals_payload(filter_name: str | None = None) -> dict:
    """Every registered app's proposal cards and latest critique state.

    `repos` carries every registered name so the tab can render a group -- and
    so its critique controls -- for an app with no open proposals at all.
    `capture_repos` names the apps owning a run bundle, so the tab can warn
    before the click that a critique has no evidence yet.

    Cards carry a derived `value_score` and are sorted by benefit-per-effort.
    `filter_name`, when given, restricts the list: `high` (high benefit
    tier), `quick` (S effort, medium+ benefit), `parked` (parked-low-value).
    """
    names = _registry().names()
    out = []
    for repo in names:
        tasks = {t.id: t.status for t in load_queue(repo)}
        for p in proposals.load(repo):
            card = dataclasses.asdict(p)
            card["value_score"] = proposals.value_score(p)
            # The queue is the authority once a proposal is approved: a
            # blocked task must not render as the last batch's `failed`.
            card["task_status"] = tasks.get(p.task_id, "") if p.task_id else ""
            out.append(card)
    # Apply filter.
    if filter_name == "high":
        out = [c for c in out if c.get("benefit_tier") == "high"]
    elif filter_name == "quick":
        out = [c for c in out if c.get("effort") == "S"
               and c.get("benefit_tier") in ("high", "medium")]
    elif filter_name == "parked":
        out = [c for c in out if c.get("status") == "parked-low-value"]
    # Sort by value_score desc, priority asc, created asc.
    _PRIO = {"S1": 0, "S2": 1, "S3": 2}
    out.sort(key=lambda c: (-c.get("value_score", 0.0),
                             _PRIO.get(c.get("priority", "S3"), 9),
                             c.get("created", "")))
    critiques = {}
    for c in _critiques_or_warn():
        critiques[c.repo] = {"id": c.id, "status": c.status, "note": c.note,
                             "question": c.question}
    # The apps that can be critiqued: the same bundle scan /api/runs serves,
    # so the header warns before the click without a second per-tick fetch.
    capture_repos = sorted({b.meta.app for _, b in _bundles() if b.meta.app})
    return {"proposals": out, "critiques": critiques, "repos": list(names),
            "capture_repos": capture_repos}


def _active_critique(repo: str) -> bool:
    """A running or parked critique owns the repo for dispatch purposes."""
    for c in _critiques_or_warn():
        if c.repo == repo and c.status in ("running", "parked"):
            return True
    return False


def _last_gate_for(repo: str):
    """The newest recorded gate for a repo, for the panel's history line."""
    for bid in reversed(batch_mod.list_batches()):
        try:
            b = batch_mod.load(bid)
        except ValueError:
            continue
        if b.repo == repo and b.gate:
            return {"passed": b.gate.get("passed"),
                    "reason": b.gate.get("reason", "")}
    return None


def _annotations() -> dict:
    """Human annotations, or none. The card chip is a hint; a corrupt file
    must not take down /api/pending or the rail's unlanded count."""
    try:
        return summaries.notes()
    except ValueError:
        return {}


def _landing_is_current(record, commits) -> bool:
    """Whether a landing verdict belongs to work still on the branch.

    Landing records outlive their branch. Without this check, the newest
    record is re-attached to whatever commit appears next, so an old
    emulator failure reads as the new commit's failure and the operator is
    asked to retry work that never failed.
    """
    current = {str(c.get("sha", "")) for c in (commits or ())
               if isinstance(c, dict)}
    current.discard("")
    recorded = {str(c.get("sha", "")) for c in (record.commits or ())
                if isinstance(c, dict)}
    if record.work_tip:
        recorded.add(str(record.work_tip))
    recorded.discard("")
    return bool(current & recorded)


def _pending_payload() -> dict:
    """The To-land panel's per-repo view: what is on the work branch, whether
    the repo is busy, the latest landing, the last recorded gate, and whether
    any unlanded commit carries a human annotation (the card's `tainted`)."""
    known = _annotations()
    repos = []
    for repo in _registry().names():
        path = app_root(repo)
        status = landing.status_for(path)
        discarded = landing.reverted_shas(repo)
        hidden = discarded | landing.reverted_revert_shas(repo)
        commits = [c for c in status["commits"] if c["sha"] not in hidden]
        latest = landing.latest_for(repo)
        last_repair = repair.latest_for(repo)
        last_gate = _last_gate_for(repo)
        # A terminal failure with nothing left on the work branch is dead
        # history, not current work. Keeping it as the repo's landing makes
        # every client (rail dot, app header, Needs You card) advertise a
        # retry that cannot happen.
        stale_landing = bool(
            latest is not None
            and latest.status in ("held", "failed", "exhausted",
                                  "infra_failed")
            and not _landing_is_current(latest, commits))
        if (latest is not None and not stale_landing
                and latest.status in ("failed", "exhausted") and latest.gate):
            # The chip must tell the truth about the failure the Fix button
            # exists for: a failed landing's own gate outranks the newest
            # batch gate, which may belong to an older, passing run.
            last_gate = {"passed": latest.gate.get("passed"),
                         "reason": latest.gate.get("reason", "")}
        busy_reason = _action_busy_reason(repo, include_install=False)
        repos.append({
            "repo": repo,
            "base": status["base"],
            "commits": commits,
            # Only the discards still on the branch: a landed (or otherwise
            # emptied) foreman/work must not show a historical count.
            "reverted": sum(1 for c in status["commits"]
                            if c["sha"] in discarded),
            "dirty": status["dirty"],
            "note": status["note"],
            "busy": busy_reason is not None,
            "busy_reason": busy_reason or "",
            "auto_land": _registry().auto_land_for(repo),
            "landing": None if latest is None or stale_landing else {
                "id": latest.id, "status": latest.status,
                "note": latest.note, "post": latest.post,
                "mode": latest.mode, "tier": latest.tier,
                "bundle": latest.bundle, "work_tip": latest.work_tip},
            # The card's fix state: the newest repair session for the repo.
            # The chip reads it; the Fix button renders only while the
            # latest landing is a failure an agent can act on.
            "repair": None if last_repair is None else {
                "id": last_repair.id, "status": last_repair.status,
                "note": last_repair.note},
            "repairable": (latest is not None and not stale_landing
                           and repair.repairable(latest)),
            "last_gate": last_gate,
            # The card chip, from the same annotations the summary's
            # provenance reads; the note text itself stays in the pane.
            "tainted": any(f"{repo}:{c['sha']}" in known for c in commits),
        })
    return {"repos": repos}


# _pending_payload() shells out to git per repo; the rail polls the overview
# every few seconds, so a short cache keeps that poll cheap without the
# unlanded count visibly drifting.
_PENDING_CACHE = {"at": 0.0, "value": 0}


def _unlanded_count() -> int:
    now = time.time()
    if now - _PENDING_CACHE["at"] > 10:
        n = 0
        for r in _pending_payload().get("repos", []):
            n += len(r.get("commits") or [])
        _PENDING_CACHE.update(at=now, value=n)
    return _PENDING_CACHE["value"]


def _landing_attention_items() -> list[landing.Landing]:
    """Held, exhausted, or infra_failed landings with active pending commits."""
    out: list[landing.Landing] = []
    for repo in _registry().names():
        latest = landing.latest_for(repo)
        if latest is None or latest.status not in ("held", "exhausted", "infra_failed"):
            continue
        try:
            root = app_root(repo)
            if not landing._has_branch(root, landing.WORK_BRANCH):
                continue
            active = landing.active_pending_commits(repo, root)
            if not active:
                continue
            if not _landing_is_current(latest, active):
                continue
        except (Refusal, OSError, ValueError):
            continue
        out.append(latest)
    return out


# (_AUTO_ANSWER_LOCK, _AUTO_ANSWER_ACTIVE, _CRITIQUE_REVIEW_LOCK,
# _CRITIQUE_REVIEW_ACTIVE are imported from orchestrator above.)


def _is_auto_answering(session_id: str, question: dict | None) -> bool:
    """True while a parked `question` form is actively being resolved in the background."""
    if not session_id or not isinstance(question, dict):
        return False
    if question.get("kind") != "question":
        return False
    with _AUTO_ANSWER_LOCK:
        if any(sid == session_id for sid, _fid in _AUTO_ANSWER_ACTIVE):
            return True
    return auto_answer.has_resolving_for_session(session_id)


def _needs_you() -> list[dict]:
    """Everything parked waiting on the operator: batches, critiques, probes, repairs, and held/exhausted landings."""
    out = []
    for bid in batch_mod.list_batches():
        try:
            b = batch_mod.load(bid)
        except ValueError:
            continue
        for e in b.entries:
            if e.status == "parked":
                if _is_auto_answering(e.session_id, e.question):
                    continue
                out.append({"kind": "batch", "app": b.repo, "id": bid,
                            "task": e.task_id,
                            "title": (e.question or {}).get("title", "")})
    for c in _critiques_or_warn():
        if c.status == "parked":
            out.append({"kind": "critique", "app": c.repo, "id": c.id,
                        "task": "",
                        "title": (c.question or {}).get("title", "")})
    for p in _probes_or_warn():
        if p.status == "parked":
            out.append({"kind": "probe", "app": p.app, "id": p.id,
                        "task": "",
                        "title": (p.question or {}).get("title", "")})
    for r in _repairs_or_warn():
        if r.status == "parked":
            if _is_auto_answering(r.session_id, r.question):
                continue
            out.append({"kind": "repair", "app": r.repo, "id": r.id,
                        "task": "",
                        "title": (r.question or {}).get("title", "")})
    for l in _landing_attention_items():
        out.append({"kind": "landing", "app": l.repo, "id": l.id,
                    "task": l.status, "title": l.note or l.status})
    return out


def _overview_payload() -> dict:
    """The rail's cheap poll: service health, web URL, counts, parked work."""
    reg = _registry()
    names = reg.names()
    tasks = [t for name in names for t in load_queue(name)]
    pending = [t for t in tasks if t.status == "pending"]
    props = [p for name in names for p in proposals.load(name)
             if p.status == "open"]
    high_value = [p for p in props if p.benefit_tier == "high"]
    needs = _needs_you()
    # Count every open leftover, but only registered apps: this poll runs every
    # two seconds, so it must not walk the foreman/family docs. The short cache
    # keeps even the registered-app scan cheap.
    try:
        plan_scan = plans.scan_all_cached(reg, {})
    except (OSError, ValueError):
        plan_scan = {}
    plans_open = sum(1 for rows in plan_scan.values() for i in rows
                     if not i.done)
    try:
        budget_active = 1 if budget.is_running() else 0
    except (OSError, ValueError):
        budget_active = 0
    try:
        unsynced_notes = len(fieldnotes.partition_notes()[0])
    except (OSError, ValueError):
        unsynced_notes = 0
    landing_attn = sum(1 for n in needs if n.get("kind") == "landing")
    return {"opencode": "up" if _service_up() else "down",
            "web": web_url(),
            "pricing": pricing.block(),
            "counts": {"queue_pending": len(pending),
                       "runs_active": len(_live_batch_repos()),
                       "runs_queued": len(_queued_batch_repos()),
                       "landings_active": len(_LANDING | _AUTOLAND_WAITING),
                       "probes_active": _probes_active(),
                       "critiques_active": _critique_count(),
                       "repairs_active": _repair_count(),
                       "needs_you": len(needs),
                       "unlanded_commits": _unlanded_count(),
                       "landing_attention": landing_attn,
                       "field_notes_unsynced": unsynced_notes,
                       "proposals_pending": len(props),
                       "plans_open": plans_open,
                       "budget_active": budget_active,
                       "proposals_high_value": len(high_value)},
            "device": _device_block(),
            "needs_you": needs}


def _repo_diff_text(repo: str) -> str | None:
    """The repo's work-branch diff text, or None when there is no base branch.

    This is the long-standing /api/repos/{repo}/diff body: stdout, else git's
    own stderr, else the empty-branch sentinel. Callers that need "is there a
    real diff" use `_has_commits`, not the string's truthiness: a missing work
    branch surfaces here as git's error text, not as None.
    """
    p = app_root(repo)
    try:
        base = landing.base_branch(p)
    except Refusal:
        return None
    # The pretty format is pinned: a user-level format.pretty=oneline would
    # otherwise change this body, and `_has_commits` would read a real log as
    # empty (summaries silently 404). medium is `git log`'s own default, and
    # color is off, so the /diff route's --stat --patch output is unchanged.
    out = subprocess.run(
        ["git", "-C", str(p), "-c", "color.ui=false",
         "-c", "format.pretty=medium",
         "log", "--stat", "--patch",
         f"{base}..{landing.WORK_BRANCH}"],
        capture_output=True, text=True)
    return out.stdout or out.stderr or "(nothing to land)"


def _has_commits(diff_text: str | None) -> bool:
    """True when the text is a real `git log` body.

    Any non-empty log opens with `commit <sha>`; the empty sentinel and git's
    stderr do not, so an empty branch or a diff command that failed is not
    something to generate a summary of.
    """
    return bool(diff_text) and diff_text.startswith("commit ")


def _summary_record(repo: str):
    """Newest summary for the repo's current diff, or None.

    The diff text comes back either way so the caller can tell "nothing to
    summarise" from "no summary yet"."""
    text = _repo_diff_text(repo)
    if not _has_commits(text):
        return None, text
    sha = summaries.diff_sha(text)
    s = summaries.load(summaries.key_for(repo, sha))
    return (summaries.freshen(s) if s else None), text


def _summary_facts(repo: str, commits: list[dict]):
    """The prompt facts for one generation: shas, subjects, task lines, gate,
    source. Task ids and the gate come from the batch entry whose proof commit
    matches a pending commit; the queue supplies those tasks' summaries."""
    shas = [c["sha"] for c in commits]
    subjects = [c["subject"] for c in commits]
    matched: dict[str, tuple[str, dict | None]] = {}
    for bid in reversed(batch_mod.list_batches()):
        try:
            b = batch_mod.load(bid)
        except ValueError:
            continue
        if b.repo != repo:
            continue
        for e in b.entries:
            proof = e.proof if isinstance(e.proof, dict) else {}
            commit = str(proof.get("commit") or "")
            if commit:
                matched.setdefault(commit, (e.task_id, b.gate))
    tasks = {t.id: t for t in load_queue(repo)}
    lines: list[str] = []
    seen: set[str] = set()
    gate = None
    source = ""
    for sha in shas:
        hit = next((v for commit, v in matched.items()
                    if commit == sha or commit.startswith(sha)
                    or sha.startswith(commit)), None)
        if hit is None:
            continue
        task_id, batch_gate = hit
        if gate is None:
            gate = batch_gate
        t = tasks.get(task_id)
        if t is not None and task_id not in seen:
            seen.add(task_id)
            lines.append(f"{task_id}: {t.summary}")
            if not source:
                source = provenance_source(t)
    return shas, subjects, lines, gate, source


def _summary_bg(repo, diff_text, shas, subjects, tasks, provenance) -> None:
    """The background generation via OpenCode, preferring free_pool with paid fallback."""
    reg = _registry()
    c = safe_client()
    allow_paid = _paid_quota_allowed(reg, c)
    chosen_ref, chosen_tier = model_pool.resolve_for_role(
        reg, "summary", allow_paid_fallback=allow_paid,
    )
    if chosen_ref is None:
        summaries.save(summaries.Summary(
            repo=repo, shas=tuple(shas or ()),
            diff_sha256=summaries.diff_sha(diff_text),
            status="failed", text=None, provenance=provenance or {},
            meta={}, error="no free model available while OpenCode Go quota is paused",
            started_at=_now(),
        ))
        return
    model_label = registry.format_model(chosen_ref) or "executor"

    def _transport(sys_p, usr_p, _m, _k):
        tried: set[str] = set()
        ref = chosen_ref
        tier = chosen_tier
        failovers = 0
        cli = c or client()
        while True:
            try:
                return summaries.call_opencode(sys_p, usr_p, ref, cli)
            except OSError as exc:
                kind = model_pool.classify_error(str(exc))
                if tier == "free" and model_pool.is_failover_error(kind):
                    model_pool.record_failure(ref, str(exc), kind=kind)
                    key = registry.format_model(ref)
                    if key:
                        tried.add(key)
                    failovers += 1
                    nxt = None
                    nxt_tier = ""
                    if failovers < model_pool.MAX_FREE_FAILOVERS:
                        nxt, nxt_tier = model_pool.resolve_for_role(
                            reg, "summary", allow_paid_fallback=allow_paid, exclude=tried,
                        )
                    elif allow_paid:
                        nxt, nxt_tier = reg.model, "paid"
                    if nxt is not None and registry.format_model(nxt) != key:
                        ref, tier = nxt, nxt_tier
                        continue
                raise

    summaries.generate(
        repo, diff_text, shas=shas, subjects=subjects,
        tasks=tasks, provenance=provenance,
        transport=_transport,
        key="",
        model=model_label,
    )


def _land_bg(record) -> None:
    """The background landing.

    `land` guards its own flow, but its preconditions re-run first, outside
    that guard: a tree dirtied or a branch deleted between the route's check
    and this thread would otherwise leave the record `running` forever. Close
    it as failed (only if still running) and release the claim on every path.
    """
    try:
        root = app_root(record.repo)
        commits_for_dec = list(record.commits or ())
        lineage = record.lineage_id
        if not lineage:
            try:
                active_for_dec = landing.active_pending_commits(record.repo, root)
                lineage = landing.lineage_for(active_for_dec or commits_for_dec)
            except (Refusal, OSError):
                lineage = landing.lineage_for(commits_for_dec)
        decs = _decisions_for_commits(record.repo, commits_for_dec, lineage)
        out = landing.land(record.repo, root, prove_run,
                           record=record, decisions=decs)
        _maybe_propagate_landing(out, commits_for_dec)
    except Exception as exc:                              # noqa: BLE001
        try:
            current = landing.load(record.id)
        except ValueError:
            current = None
        if current is not None and current.status == "running":
            landing.finish(current, "failed",
                           f"{type(exc).__name__}: {exc}")
    finally:
        _LANDING.discard(record.repo)


def _newest_valid_bundle(app: str, candidates, runs_dir: Path):
    for _, rid in sorted(candidates, reverse=True):
        try:
            b = read_bundle(runs_dir / rid)
        except (ValueError, OSError):
            continue
        if b.meta.app == app:
            return rid, b
    return None


def _latest_bundle(repo: str):
    """The newest bundle for an app, by (started, run id); None when none.

    Same ordering rule as _previous_bundle: lexicographic run names would pick
    a successor as predecessor in a family that numbers runs `run-11`.
    Only meta.json is parsed for selection; matching candidates are fully
    validated newest-first so a corrupt newer run still falls back to the
    next valid one, exactly as a full scan did.
    """
    runs_dir = _runs_dir()
    candidates = []
    for rid in _run_ids():
        try:
            meta = read_bundle_meta(runs_dir / rid)
        except (ValueError, OSError):
            continue
        if meta.app == repo:
            candidates.append((meta.started, rid))
    return _newest_valid_bundle(repo, candidates, runs_dir)


def _latest_bundles() -> dict[str, tuple[str, RunBundle]]:
    """Newest valid bundle per app in one metadata scan."""
    runs_dir = _runs_dir()
    by_app: dict[str, list[tuple[str, str]]] = {}
    for rid in _run_ids():
        try:
            meta = read_bundle_meta(runs_dir / rid)
        except (ValueError, OSError):
            continue
        by_app.setdefault(meta.app, []).append((meta.started, rid))
    out: dict[str, tuple[str, RunBundle]] = {}
    for app, candidates in by_app.items():
        found = _newest_valid_bundle(app, candidates, runs_dir)
        if found is not None:
            out[app] = found
    return out


# Autopilot can reuse one scan for all apps when this is the real function;
# monkeypatched `_latest_bundle` callables simply do not carry the attribute.
_latest_bundle.all_bundles = _latest_bundles


def _proposal_store_repo(proposal_id: str) -> str:
    """The repo an id names: ids are `repo:proposal:<digest>`."""
    repo, sep, rest = proposal_id.partition(":proposal:")
    return repo if sep and rest else ""












def device_for(repo: str, serial: str = ""):
    """The device an app's serial resolves to. The tests' injection point;
    `serial` overrides the registry/probe default (the emulator walk)."""
    from device import connect
    return connect(appstate.ADB_DEFAULT,
                   serial or probe.serial_for(repo, _registry()))


def probe_preflight(repo: str, path: Path, pkg: str, serial: str = ""):
    """Build + install the debug copy before a probe starts. Injection point."""
    return install.preflight(path, pkg, device_for(repo, serial), prove_run)


def ensure_probe_emulator(serial: str = "") -> None:
    """Ensure the TT9 emulator is booted and agent-ready. Injection point.

    If `serial` is not attached, boots the AVD detached and runs
    `emulator.prepare`. If already attached, checks `emulator.sanity` and
    prepares it if any check fails (e.g. stale geometry or Gboard takeover).
    """
    import emulator
    from device import connect
    target = serial or emulator.EMU_SERIAL
    adb = Path(appstate.ADB_DEFAULT)
    try:
        dev = connect(adb, target)
    except (DeviceRefusal, DeviceError):
        emulator.boot_emulator(adb_path=appstate.ADB_DEFAULT, serial=target)
        emulator.prepare(adb_path=appstate.ADB_DEFAULT, serial=target)
        return
    checks = emulator.sanity(dev, smoke=False)
    if not all(ok for _, ok, _ in checks):
        emulator.prepare(adb_path=appstate.ADB_DEFAULT, serial=target)






def _device_connected() -> bool:
    """Does adb answer for the first registered app's serial? Cached ~5 s.

    The rail polls every 2 s; a device check per poll would spawn adb twice a
    second for a fact that changes on cable timescales.
    """
    if time.time() - _DEVICE_CACHE["at"] > 5:
        value = False
        try:
            names = _registry().names()
            if names:
                device_for(names[0])
                value = True
        except Exception:                                  # noqa: BLE001
            value = False
        _DEVICE_CACHE.update(at=time.time(), value=value)
    return _DEVICE_CACHE["value"]


def _device_block() -> dict:
    """The overview's device block: the rail button's whole state.

    Never raises: a corrupt registry or a failing adb must not take down the
    Rail's cheap poll.
    """
    try:
        job = install.latest()
    except (OSError, ValueError):
        job = None
    probe_app = ""
    for p in _probes_or_warn():
        if p.status in ("running", "parked"):
            probe_app = p.app
            break
    block = {"connected": False, "probe": probe_app, "job": None, "note": ""}
    try:
        block["connected"] = _device_connected()
    except Exception:                                      # noqa: BLE001
        pass
    if job is not None:
        try:
            if job.status == "running":
                block["job"] = install.job_block(job)
            block["note"] = install.summary_of(job)
        except ValueError:
            pass
    return block


def _done_working_bg(job, apps) -> None:
    """The background job. Releases the device claim on every path.

    On an unexpected exception the record is reloaded before being finished:
    `done_working` saves after every entry, and finishing the *initial*
    object would clobber the partial record those saves wrote.
    """
    try:
        install.done_working(job, apps, device_for, prove_run,
                             _repo_busy_reason)
    except Exception as exc:                              # noqa: BLE001
        try:
            current = install.load(job.id)
        except (OSError, ValueError):
            current = job
        install.finish(current, "failed", f"{type(exc).__name__}: {exc}")
    finally:
        _INSTALL_JOB["id"] = ""






def _dispatch_all(reg) -> dict:
    """Create one batch per app with pending work; the tick owns starting.

    The per-repo guard still applies: a repo already holding a batch is
    skipped by name, never given a second one. The cap is deliberately not
    consulted -- every created batch may have to wait for a session slot.
    """
    created: list[dict] = []
    skipped: list[dict] = []
    with _DISPATCH_LOCK:
        for repo in reg.names():
            try:
                if repo in _busy_repos():
                    skipped.append({"repo": repo,
                                    "why": "a batch is already active"})
                    continue
                pending = [t.id for t in load_queue(repo)
                           if t.status == "pending"]
                if not pending:
                    skipped.append({"repo": repo, "why": "nothing to dispatch"})
                    continue
                b = batch_mod.new_batch(repo, pending, _now(), origin="manual")
                batch_mod.save(b)
            except (OSError, ValueError) as exc:
                # One unreadable queue or unwritable record must not kill the
                # pass mid-loop: name the repo and its error, keep going, and
                # the route still answers JSON.
                skipped.append({"repo": repo,
                                "why": f"dispatch failed: {exc}"})
                continue
            created.append({"repo": repo, "batch": b.id, "tasks": len(pending)})
    return {"batches": created, "skipped": skipped}




def _transcript(messages: list[dict]) -> list[dict]:
    """Flatten chronological messages into reader rows, oldest first.

    A row is `{role, text, tools}` with role `you` (a user prompt), `agent`
    (assistant text and the names of the tools it called) or `idle` (the turn
    boundary and its outcome). The wire shape is measured: user messages carry
    top-level `text`; assistant messages carry `content` parts of
    `{type: "text", text}` and `{type: "tool", name}`. Only the last 60 rows
    are kept -- the transcript is a window, not an archive.
    """
    rows: list[dict] = []
    for m in messages:
        kind = m.get("type")
        if kind == "user":
            rows.append({"role": "you", "text": str(m.get("text", "")),
                         "tools": []})
        elif kind == "assistant":
            parts = m.get("content") or []
            text = "\n".join(str(p.get("text", "")) for p in parts
                             if p.get("type") == "text" and p.get("text"))
            tools = [str(p.get("name", "")) for p in parts
                     if p.get("type") == "tool"]
            rows.append({"role": "agent", "text": text, "tools": tools})
        elif kind == "idle":
            rows.append({"role": "idle", "text": str(m.get("outcome", "")),
                         "tools": []})
    return rows[-60:]


def _live_entry(bid: str, task_id: str):
    """The entry a live/answer request names, or a named refusal.

    Returns (entry, None) or (None, (status, body)) so both routes answer the
    same unknown-batch / unknown-task / no-session refusals one way.
    """
    try:
        b = batch_mod.load(bid)
    except ValueError:
        return None, (404, b"no such batch")
    entry = next((e for e in b.entries if e.task_id == task_id), None)
    if entry is None:
        return None, (404, b"no such task")
    if not entry.session_id:
        return None, (404, b"no session for this task")
    return entry, None


def _critique_for_live(cid: str):
    """The critique a live/answer request names, or a named refusal.

    Returns (critique, None) or (None, (status, body)), the same contract as
    _live_entry so every park type refuses an unknown id one way.
    """
    try:
        c = critique.load(cid)
    except ValueError:
        return None, (404, b"no such critique")
    if not c.session_id:
        return None, (404, b"no session for this critique")
    return c, None


def _probe_for_live(pid: str):
    """The probe a live/answer request names, or a named refusal."""
    try:
        p = probe.load(pid)
    except ValueError:
        return None, (404, b"no such probe")
    if not p.session_id:
        return None, (404, b"no session for this probe")
    return p, None


def _repair_for_live(rid: str):
    """The repair a live/answer request names, or a named refusal."""
    try:
        r = repair.load(rid)
    except ValueError:
        return None, (404, b"no such repair")
    if not r.session_id:
        return None, (404, b"no session for this repair")
    return r, None


def _session_alive(client, session_id: str) -> bool:
    """Whether the session endpoint still owns `session_id`.

    Only consulted after a park read answered 404: /form and /permission have
    answered SessionNotFound in a transient window while the session itself
    was alive (2026-10-05 live probe run). `session()` is ok404, so None is
    the service's own verdict; a failed check reports alive, because a hiccup
    there must not tell the UI the session is gone.
    """
    import opencode_client
    try:
        return client.session(session_id) is not None
    except (opencode_client.ServiceUnavailable, opencode_client.ServiceError,
            OSError, ValueError):
        return True


def _live_payload(session_id: str, status: str):
    """The transcript and waiting controls one live GET returns.

    Batch entries, critiques and probes park in the same measured shapes, so
    the service read, the error mapping and the waiting payload live here once.
    Returns (payload, None) or (None, (status, body)).
    """
    import opencode_client
    try:
        c = client()
        forms = c.forms(session_id)
        perms = c.permissions(session_id)
        messages = c.messages(session_id)
        session = c.session(session_id) or {}
    except opencode_client.ServiceUnavailable as exc:
        return None, (503, f"OpenCode service unavailable: {exc}".encode("utf-8"))
    except opencode_client.ServiceError as exc:
        # A reachable service that answers 404 has forgotten the session (it
        # ended or was deleted) -- unless it is the measured transient
        # park-404: /form and /permission answered SessionNotFound while the
        # session lived (2026-10-05). The session endpoint tells the two
        # apart; a live session is a distinct, retryable error, not "gone".
        if exc.status == 404:
            if not _session_alive(c, session_id):
                return None, (404, b"session is gone")
            return None, (503, b"park state unavailable; refresh")
        return None, (
            502,
            f"OpenCode service {exc.status}: {exc.body[:300]}".encode("utf-8"))
    except (OSError, ValueError) as exc:
        # Discovery could not even produce a client: unreachable.
        return None, (503, f"OpenCode service unavailable: {exc}".encode("utf-8"))
    if forms:
        first = forms[0]
        fid = str(first.get("id", ""))
        waiting = {"kind": "question",
                   "form_id": fid,
                   "title": str(first.get("title", "")),
                   "fields": first.get("fields") or []}
        aa = auto_answer.find_for_form(session_id, fid)
        if aa is not None and aa.status in ("escalated", "failed"):
            waiting["auto_answer"] = {
                "id": aa.id,
                "status": aa.status,
                "significance": aa.significance,
                "suggested_answer": aa.proposer_answer,
                "reasoning": aa.proposer_reasoning,
                "verifier_verdict": aa.verifier_verdict,
                "verifier_reason": aa.verifier_reason,
            }
    elif perms:
        first = perms[0]
        waiting = {"kind": "permission",
                   "request_id": str(first.get("id", "")),
                   "action": str(first.get("action", "")),
                   "resources": [str(r) for r in
                                 (first.get("resources") or [])]}
    else:
        waiting = None
    # Read-only: live state belongs to the service; the record is what the
    # dispatcher polled, never rewritten from a GET.
    return {"session_id": session_id, "status": status,
            "messages": _transcript(messages),
            "cost": session.get("cost", 0),
            "waiting": waiting}, None


def _answer_payload(session_id: str, payload: dict):
    """Reply to whatever is waiting on `session_id`.

    Only an explicit route answers: a form reply or a permission decision is
    the human's, and nothing here picks for them. The reply must name the
    identity the UI displayed; a form or request replaced since then would
    turn stale values into a silent wrong answer. Returns ({"ok": True}, None)
    or (None, (status, body)); it never mutates a record.
    """
    import opencode_client
    try:
        c = client()
        forms = c.forms(session_id)
        if forms:
            answer = payload.get("answer")
            if not isinstance(answer, dict) or not answer:
                return None, (400, b"answer must be a non-empty object")
            form = forms[0]
            if (str(payload.get("form_id", ""))
                    != str(form.get("id", ""))):
                return None, (409, b"the question changed; refresh")
            c.reply_form(session_id, str(form.get("id", "")), answer)
            return {"ok": True}, None
        perms = c.permissions(session_id)
        if perms:
            decision = str(payload.get("decision", ""))
            if decision not in ("once", "always", "reject"):
                return None, (400, b"decision must be once, always or reject")
            request = perms[0]
            if (str(payload.get("request_id", ""))
                    != str(request.get("id", ""))):
                return None, (409, b"the request changed; refresh")
            c.reply_permission(session_id,
                               str(request.get("id", "")), decision)
            return {"ok": True}, None
    except opencode_client.ServiceUnavailable as exc:
        return None, (503, f"OpenCode service unavailable: {exc}".encode("utf-8"))
    except opencode_client.ServiceError as exc:
        # The service is reachable and refused the reply (e.g. the turn moved
        # on). Its body is the named reason; 409, not 503. A 404 needs the
        # session check first: the park endpoints answered SessionNotFound
        # transiently while the session lived (2026-10-05), and only a session
        # the service has actually forgotten is "gone".
        if exc.status == 404:
            if not _session_alive(c, session_id):
                return None, (404, b"session is gone")
            return None, (409, b"park state unavailable; refresh")
        return None, (409, exc.body.encode("utf-8"))
    except (OSError, ValueError) as exc:
        return None, (503, f"OpenCode service unavailable: {exc}".encode("utf-8"))
    return None, (409, b"nothing is waiting")


def _next_question(session_id: str):
    """The park snapshot after an answer, or None.

    Best effort: the answer has already landed, and a service hiccup while
    reading the next park must not turn a successful reply into an error. The
    poll tick reconciles whatever this misses.
    """
    import opencode_client
    from dispatch import park_snapshot
    try:
        return park_snapshot(client(), session_id)
    except (opencode_client.ServiceUnavailable, opencode_client.ServiceError,
            OSError, ValueError):
        return None


class ForemanHTTPServer(_StdThreadingHTTPServer):
    """Threaded HTTP server that ignores client-disconnect errors."""

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError,
                            ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


# `serve()` looks this name up at call time (tests replace it with a fake
# server); default it to the disconnect-tolerant subclass.
ThreadingHTTPServer = ForemanHTTPServer


class ForemanRequestHandler(BaseHTTPRequestHandler):
    server_version = "foreman/0.1"

    # ---- plumbing -------------------------------------------------------
    def log_message(self, fmt, *args):  # quiet by default
        pass

    def _deny_foreign_origin(self) -> bool:
        """Reject non-local requests. Ported from superpowers-kanban.

        Host header must be local for every request. Origin header, when
        present, must parse to a local hostname. Prefix-matching is not
        used: http://localhost.evil.example must be rejected.
        """
        host = self.headers.get("Host", "")
        if not _host_is_local(host):
            self._send(403, b"forbidden host", "text/plain")
            return True
        origin = self.headers.get("Origin", "")
        if origin and not _origin_is_local(origin):
            self._send(403, b"forbidden origin", "text/plain")
            return True
        return False

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, obj) -> None:
        self._send(status, (json.dumps(obj) + "\n").encode("utf-8"), "application/json")

    def _json_body(self):
        """The POST body as a dict, or a named refusal.

        Every answer route refuses an unparseable or non-object body the same
        way. Returns (payload, None) or (None, (status, body)).
        """
        try:
            payload = json.loads(self.rfile.read(
                int(self.headers.get("Content-Length", "0"))) or b"{}")
        except ValueError:
            return None, (400, b"unparseable body")
        if not isinstance(payload, dict):
            return None, (400, b"unparseable body")
        return payload, None

    # ---- GET -------------------------------------------------------------
    def do_GET(self):  # noqa: N802
        if self._deny_foreign_origin():
            return
        path = urlparse(self.path).path

        if path == "/" or path == "/index.html":
            return self._file(STATIC / "index.html", "text/html")
        if path.startswith("/static/"):
            name = path[len("/static/"):]
            # One safe segment per path component (static/js/*.js); never a
            # dot segment, empty segment or anything _SAFE rejects.
            parts = name.split("/")
            if (not name or any(p in ("", ".", "..") for p in parts)
                    or not all(_SAFE.match(p) for p in parts)):
                return self._send(400, b"bad path", "text/plain")
            return self._file(STATIC / name, mimetypes.guess_type(name)[0] or "application/octet-stream")

        if path == "/api/runs":
            out = []
            for rid, b in _bundles():
                out.append({"run_id": rid, "app": b.meta.app,
                            "source": b.meta.source, "shots": len(b.shots),
                            "started": b.meta.started})
            return self._json(200, out)

        m = _SHOT_RE.match(path)
        if m:
            rid, name = m.groups()
            if not _SAFE.match(rid) or not _SAFE.match(name):
                return self._send(400, b"bad path", "text/plain")
            p = appstate.RUNS_DIR / rid / "shots" / name
            if not p.is_file():
                return self._send(404, b"no such shot", "text/plain")
            return self._file(p, "image/png")

        m = _RUN_RE.match(path)
        if m:
            rid = m.group(1)
            root = appstate.RUNS_DIR / rid
            if not root.is_dir():
                return self._send(404, b"no such run", "text/plain")
            try:
                b = read_bundle(root)
            except ValueError as exc:
                return self._send(400, str(exc).encode("utf-8"), "text/plain")
            prev = _previous_bundle(rid)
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
                "meta": {"app": b.meta.app, "source": b.meta.source,
                         "build_sha": b.meta.build_sha, "device": b.meta.device,
                         "started": b.meta.started},
                "items": items,
                "progress": list(session.progress(show_unchanged=True)),
            }
            if prev is not None:
                resp["prev_run_id"] = prev.root.name
            return self._json(200, resp)

        if path == "/api/queue/brief":
            task_id = urlparse(self.path).query
            task_id = task_id[len("task="):] if task_id.startswith("task=") else ""
            task_id = unquote(task_id)
            for repo in _registry().names():
                for t in load_queue(repo):
                    if t.id == task_id:
                        from dispatch import brief_for
                        return self._send(200, brief_for(t, app_root(repo))
                                          .encode("utf-8"),
                                          "text/plain; charset=utf-8")
            return self._send(404, b"no such task", "text/plain")

        if path == "/api/queue":
            rows: list[dict] = []
            for repo in _registry().names():
                rows.extend(_queue_rows(repo))
            return self._json(200, rows)

        if path == "/api/status":
            states: dict[str, int] = {}
            for bid in batch_mod.list_batches():
                try:
                    b = batch_mod.load(bid)
                except ValueError:
                    continue
                for e in b.entries:
                    states[e.status] = states.get(e.status, 0) + 1
            return self._json(200, {
                "opencode": "up" if _service_up() else "down", "web": web_url(),
                "max_concurrent": _registry().max_concurrent,
                # A live batch-repo count, deliberately not the `states`
                # entry sum above: a queued-only batch is waiting (not
                # running), while parked/proving entries still own a session
                # and count here.
                "running": len(_live_batch_repos()),
                "parked": states.get("parked", 0), "states": states,
            })

        if path == "/api/models":
            import opencode_client
            reg = _registry()
            current = registry.format_model(reg.model)
            reviewer_current = registry.format_model(reg.reviewer_model)
            classifier_current = registry.format_model(reg.classifier_model)
            try:
                models = client().models()
            except (opencode_client.ServiceUnavailable,
                    opencode_client.ServiceError, OSError, ValueError) as exc:
                eff = model_pool.effective_free_pool(reg)
                disc = model_pool.cached_discovered_pool()
                status_pool = disc if (reg.free_pool_mode == "auto" and disc) else eff
                return self._json(200, {
                    "current": current,
                    "reviewer_current": reviewer_current,
                    "classifier_current": classifier_current,
                    "free_pool": [registry.format_model(m) for m in eff],
                    "free_pool_mode": reg.free_pool_mode,
                    "free_pool_providers": list(reg.free_pool_providers),
                    "free_pool_exclude": list(reg.free_pool_exclude),
                    "free_pool_discovered": [registry.format_model(m) for m in disc],
                    "free_pool_status": model_pool.pool_status(status_pool),
                    "providers": [],
                    "error": f"OpenCode model list unavailable: {exc}",
                })
            if reg.free_pool_mode == "auto":
                model_pool.sync_discovered_pool(models, providers=reg.free_pool_providers)
            eff = model_pool.effective_free_pool(reg)
            disc = model_pool.cached_discovered_pool()
            status_pool = disc if (reg.free_pool_mode == "auto" and disc) else eff
            return self._json(200, {"current": current,
                                    "reviewer_current": reviewer_current,
                                    "classifier_current": classifier_current,
                                    "free_pool": [registry.format_model(m) for m in eff],
                                    "free_pool_mode": reg.free_pool_mode,
                                    "free_pool_providers": list(reg.free_pool_providers),
                                    "free_pool_exclude": list(reg.free_pool_exclude),
                                    "free_pool_discovered": [registry.format_model(m) for m in disc],
                                    "free_pool_status": model_pool.pool_status(status_pool),
                                    "providers": _model_catalog(models),
                                    "error": ""})

        if path == "/api/overview":
            return self._json(200, _overview_payload())

        if path == "/api/metrics":
            import metrics as metrics_mod
            raw_days = (qs.get("days") or ["30"])[0]
            try:
                days = max(0, int(raw_days))
            except ValueError:
                days = 30
            return self._json(200, metrics_mod.compute(days=days))

        if path == "/api/plans":
            try:
                scan = _plans_scan()
            except (OSError, ValueError) as exc:
                return self._send(500, str(exc).encode("utf-8"), "text/plain")
            qs = parse_qs(urlparse(self.path).query)
            repo = qs.get("repo", [None])[0]
            if repo is not None:
                if repo not in scan:
                    return self._send(400, b"unknown repo", "text/plain")
                links = _plan_links(repo)
                return self._json(200, {
                    repo: [_plan_item_dict(i, links) for i in scan[repo]]})
            out = {}
            for name, items in scan.items():
                links = _plan_links(name)
                out[name] = [_plan_item_dict(i, links) for i in items]
            return self._json(200, out)

        if path == "/api/file":
            qs = parse_qs(urlparse(self.path).query)
            repo = qs.get("repo", [""])[0]
            rel = qs.get("path", [""])[0]
            roots = _plans_roots()
            if repo not in roots:
                return self._send(400, b"unknown repo", "text/plain")
            if not rel or Path(rel).is_absolute() or "\\" in rel:
                return self._send(400, b"a relative file path is required",
                                  "text/plain")
            root = roots[repo].resolve()
            try:
                candidate = (root / rel).resolve()
                candidate.relative_to(root)
            except (OSError, ValueError):
                return self._send(400, b"path escapes the repo", "text/plain")
            if candidate.suffix.lower() not in (".md", ".markdown", ".txt"):
                return self._send(400, b"only markdown and text files are readable",
                                  "text/plain")
            if not candidate.is_file():
                return self._send(404, b"no such file", "text/plain")
            try:
                if candidate.stat().st_size > 1_000_000:
                    return self._send(413, b"file is too large", "text/plain")
                text = candidate.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                return self._send(500, str(exc).encode("utf-8"), "text/plain")
            return self._json(200, {"repo": repo,
                                    "path": str(candidate.relative_to(root)),
                                    "content": text})

        if path == "/api/pending":
            return self._json(200, _pending_payload())

        if path == "/api/field-notes":
            try:
                unsynced, synced = fieldnotes.partition_notes()
            except (OSError, ValueError) as exc:
                return self._send(500, str(exc).encode("utf-8"), "text/plain")
            return self._json(200, {
                "unsynced": [dataclasses.asdict(n) for n in unsynced],
                "synced": [dataclasses.asdict(n) for n in synced],
                "attention": [dataclasses.asdict(l) for l in _landing_attention_items()],
            })

        if path == "/api/auto-answers":
            try:
                records, _bad = auto_answer.load_all()
            except (OSError, ValueError) as exc:
                return self._send(500, str(exc).encode("utf-8"), "text/plain")
            return self._json(200, {
                "records": [dataclasses.asdict(r) for r in records[:50]],
            })

        if path == "/api/landings":
            out = []
            for lid in landing.list_landings():
                try:
                    out.append(dataclasses.asdict(landing.load(lid)))
                except ValueError:
                    continue          # a corrupt record is skipped, not fatal
            # list_landings() is newest-first only within a repo; the panel
            # wants one history, so order globally by each record's `started`.
            out.sort(key=lambda r: (r.get("started") or "", r.get("id") or ""),
                     reverse=True)
            return self._json(200, {"landings": out})

        m = _REPO_DIFF_RE.match(path)
        if m:
            repo = m.group(1)
            if not _SAFE.match(repo) or repo not in _registry().names():
                return self._send(404, b"no such repo", "text/plain")
            body = _repo_diff_text(repo)
            if body is None:
                return self._send(404, b"no base branch", "text/plain")
            return self._send(200, body[:200_000].encode("utf-8"),
                              "text/plain; charset=utf-8")

        m = _REPO_SUMMARY_RE.match(path)
        if m:
            repo = m.group(1)
            if not _SAFE.match(repo) or repo not in _registry().names():
                return self._send(404, b"no such repo", "text/plain")
            try:
                record, text = _summary_record(repo)
            except ValueError as exc:
                # A corrupt record is named (its file path), like the other
                # strict stores; an unhandled raise would drop the connection.
                return self._send(400, str(exc).encode("utf-8"), "text/plain")
            if record is None:
                if not _has_commits(text):
                    return self._send(404, b"nothing to summarise",
                                      "text/plain")
                return self._send(404, b"no summary yet", "text/plain")
            return self._json(200, dataclasses.asdict(record))

        if path == "/api/probes":
            return self._json(200, {
                "probes": [dataclasses.asdict(p) for p in _probes_or_warn()],
                # Every registered app, so the Queue can render a probe
                # control even when the app has no queue rows.
                "repos": list(_registry().names()),
            })

        if path == "/api/proposals":
            q = urlparse(self.path).query
            params = parse_qs(q)
            filt = params.get("filter", [None])[0]
            try:
                return self._json(200, _proposals_payload(filt))
            except ValueError as exc:
                return self._send(400, str(exc).encode("utf-8"), "text/plain")

        if path == "/api/budget":
            return self._json(200, {"config": dataclasses.asdict(budget.load_config()),
                                    "running": budget.is_running(),
                                    "runs": budget.list_runs()})

        if path == "/api/autopilot":
            try:
                return self._json(200, _autopilot_payload())
            except (OSError, ValueError) as exc:
                return self._send(400, str(exc).encode("utf-8"), "text/plain")

        if path == "/api/patterns":
            pats, _bad = patterns.load_all()
            return self._json(200, {"patterns": [dataclasses.asdict(p) for p in pats]})

        if path == "/api/factory":
            reg = _registry()
            return self._json(200, {
                "unregistered": factory.discover_unregistered(reg),
                "jobs": [dataclasses.asdict(j) for j in factory.list_jobs()[:20]],
            })

        if path == "/api/digests":
            return self._json(200, {"digests": budget.list_runs()})

        if path == "/api/usage":
            qs = parse_qs(urlparse(self.path).query)
            try:
                days = int(qs.get("days", ["30"])[0])
            except (TypeError, ValueError):
                days = 30
            return self._json(200, usage.report(max(0, min(days, 3650))))

        if path == "/api/batches":
            out = []
            for bid in batch_mod.list_batches():
                try:
                    b = batch_mod.load(bid)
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
                    "entries": [_entry_summary(e) for e in b.entries],
                })
            return self._json(200, out)

        m = _BATCH_DIFF_RE.match(path)
        if m:
            bid = m.group(1)
            if not _SAFE.match(bid):
                return self._send(400, b"bad path", "text/plain")
            try:
                b = batch_mod.load(bid)
            except ValueError:
                return self._send(404, b"no such batch", "text/plain")
            try:
                root = app_root(b.repo)
            except ValueError:
                return self._send(404, b"no such repo", "text/plain")
            if not root.is_dir():
                return self._send(404, b"no such repo", "text/plain")
            wanted = [c for c in urlparse(self.path).query
                      .replace("commits=", "").split(",") if _SAFE.match(c)]
            out: list[str] = []
            for c in wanted[:20]:
                p = subprocess.run(["git", "-C", str(root), "show", "--stat",
                                    "--patch", c],
                                   capture_output=True, text=True)
                out.append(p.stdout or p.stderr)
            body = ("\n".join(out) or "(no commits recorded for this batch)").encode("utf-8")
            return self._send(200, body, "text/plain")

        m = _BATCH_RE.match(path)
        if m:
            bid = m.group(1)
            if not _SAFE.match(bid):
                return self._send(400, b"bad path", "text/plain")
            try:
                b = batch_mod.load(bid)
            except ValueError:
                return self._send(404, b"no such batch", "text/plain")
            return self._json(200, {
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

        m = _LIVE_RE.match(path)
        if m:
            bid, task_id = m.groups()
            task_id = unquote(task_id)
            if not _SAFE.match(bid):
                return self._send(400, b"bad path", "text/plain")
            entry, refusal = _live_entry(bid, task_id)
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            payload, refusal = _live_payload(entry.session_id, entry.status)
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            return self._json(200, payload)

        m = _CRITIQUE_LIVE_RE.match(path)
        if m:
            c, refusal = _critique_for_live(m.group(1))
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            payload, refusal = _live_payload(c.session_id, c.status)
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            return self._json(200, payload)

        m = _PROBE_LIVE_RE.match(path)
        if m:
            p, refusal = _probe_for_live(m.group(1))
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            payload, refusal = _live_payload(p.session_id, p.status)
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            return self._json(200, payload)

        m = _REPAIR_LIVE_RE.match(path)
        if m:
            r, refusal = _repair_for_live(m.group(1))
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            payload, refusal = _live_payload(r.session_id, r.status)
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            return self._json(200, payload)

        self._send(404, b"not found", "text/plain")

    # ---- POST ------------------------------------------------------------
    def do_POST(self):  # noqa: N802
        if self._deny_foreign_origin():
            return
        path = urlparse(self.path).path

        if path == "/api/batches/dispatch":
            try:
                payload = json.loads(self.rfile.read(
                    int(self.headers.get("Content-Length", "0"))) or b"{}")
            except ValueError:
                return self._send(400, b"unparseable body", "text/plain")
            reg = _registry()
            if payload.get("all"):
                if not ensure_service():
                    return self._send(503, b"OpenCode service unavailable",
                                      "text/plain")
                return self._json(202, _dispatch_all(reg))
            repo = str(payload.get("repo", ""))
            if repo not in reg.names():
                return self._send(400, b"unknown repo", "text/plain")
            if not ensure_service():
                return self._send(503, b"OpenCode service unavailable", "text/plain")
            wanted = set(payload.get("tasks") or [])
            with _DISPATCH_LOCK:
                if repo in _busy_repos():
                    return self._send(409, f"{repo}: a batch is already active"
                                      .encode(), "text/plain")
                tasks = load_queue(repo)
                if wanted:
                    # `blocked` is not a verdict: it means the task's starts
                    # kept being refused. The human's explicit re-run revives
                    # it and resets the start-attempt counter, so the flow has
                    # a way out of its own safety stop. `done` and `rejected`
                    # are the task's final word and stay refused.
                    verdicts = [t for t in tasks
                                if t.id in wanted and t.status in TERMINAL
                                and t.status != "blocked"]
                    if verdicts:
                        named = ", ".join(f"{t.id} ({t.status})" for t in verdicts)
                        return self._send(
                            400,
                            f"cannot re-run terminal task(s): {named}".encode(),
                            "text/plain")
                    revived = [t for t in tasks
                               if t.id in wanted and t.status == "blocked"]
                    for t in revived:
                        advance(repo, t.id, "pending", attempts=0)
                    if revived:
                        tasks = load_queue(repo)
                    pending = [t.id for t in tasks
                               if t.id in wanted and t.status in _RERUNNABLE]
                else:
                    # "Run pending": never resurrect work already under way.
                    pending = [t.id for t in tasks if t.status == "pending"]
                if not pending:
                    return self._send(400, b"nothing to dispatch", "text/plain")
                b = batch_mod.new_batch(repo, pending, _now(), origin="manual")
                batch_mod.save(b)
            # Starting is the poll loop's job, and only its job: the route
            # racing `tick` to start the same queued entry created two
            # sessions for one task. `tick` is single-threaded, and startup
            # reconcile runs before the loop, so nothing else can start an
            # entry. The 202 means "queued", not "running"; `waiting` says the
            # cap is full, so the tick will hold this one back for a slot.
            return self._json(202, {"batch": b.id, "tasks": len(pending),
                                    "waiting": _session_count()
                                               >= reg.max_concurrent})

        if path == "/api/queue/prove":
            try:
                payload = json.loads(self.rfile.read(
                    int(self.headers.get("Content-Length", "0"))) or b"{}")
            except ValueError:
                return self._send(400, b"unparseable body", "text/plain")
            repo = str(payload.get("repo", ""))
            task_id = str(payload.get("task", ""))
            reg = _registry()
            if repo not in reg.names():
                return self._send(400, b"unknown repo", "text/plain")
            if not any(t.id == task_id for t in load_queue(repo)):
                return self._send(400, b"unknown task", "text/plain")
            root = reg.path(repo)
            if not root.is_dir():
                return self._send(400, b"no such repo on disk", "text/plain")
            with _DISPATCH_LOCK:
                if repo in _busy_repos():
                    return self._send(409, f"{repo}: a batch is already active"
                                      .encode(), "text/plain")

                # The hand-driven proof shares the one prover with the
                # sessions: Gradle is heavy, and a hand-run must not race an
                # agent's proof. The waiting set stands in for the batch
                # record that does not exist until the prover starts, and it
                # is cleared only when the proof (and its record) is done, so
                # a land cannot claim the repo mid-proof.
                def job(c):
                    try:
                        return dispatch.prove_and_record(repo, task_id, root,
                                                         run=prove_run)
                    finally:
                        _HAND_PROVE_WAITING.discard(repo)

                _HAND_PROVE_WAITING.add(repo)
                _enqueue(("prove", repo, task_id), job)
            return self._json(202, {"task": task_id})

        if path == "/api/queue/sync":
            try:
                payload = json.loads(self.rfile.read(
                    int(self.headers.get("Content-Length", "0"))) or b"{}")
            except ValueError:
                return self._send(400, b"unparseable body", "text/plain")
            repo = str(payload.get("repo", ""))
            if repo not in _registry().names():
                return self._send(400, b"unknown repo", "text/plain")
            # Only THIS app's confirmations. A confirmation recorded against
            # Clock must not become a podcasts task.
            confirms = []
            for rid in _run_ids():
                confirms.extend(
                    d for d in DecisionStore(rid).all() if d.app == repo
                )
            review_findings, _links = findings_from_confirmations(repo, confirms)
            sync_repo(repo, review_findings)     # merge, never replace
            return self._json(200, _queue_rows(repo))

        if path == "/api/proposals/sync":
            try:
                payload = json.loads(self.rfile.read(
                    int(self.headers.get("Content-Length", "0"))) or b"{}")
            except ValueError:
                return self._send(400, b"unparseable body", "text/plain")
            requested = str(payload.get("repo", "")).strip()
            reg = _registry()
            if requested and requested not in reg.names():
                return self._send(400, b"unknown repo", "text/plain")
            repos = (requested,) if requested else reg.names()
            new = 0
            try:
                # One pass: the strict store's read-modify-write must not
                # interleave with another sync, an approve, or an ingestion.
                with _PROPOSALS_LOCK:
                    for repo in repos:
                        decisions = [d for rid in _run_ids()
                                     for d in DecisionStore(rid).all()
                                     if d.kind == "feature" and d.app == repo]
                        new += proposals.sync_from_decisions(
                            repo, decisions, _runs_dir())
                    body = {"new": new, **_proposals_payload()}
            except ValueError as exc:
                return self._send(400, str(exc).encode("utf-8"), "text/plain")
            return self._json(200, body)

        if path == "/api/plans/dispatch":
            try:
                payload = json.loads(self.rfile.read(
                    int(self.headers.get("Content-Length", "0"))) or b"{}")
            except ValueError:
                return self._send(400, b"unparseable body", "text/plain")
            repo = str(payload.get("repo", ""))
            item_id = str(payload.get("item_id", ""))
            reg = _registry()
            roots = _plans_roots()
            if repo not in roots:
                return self._send(400, b"unknown repo", "text/plain")
            if repo not in reg.names():
                return self._send(400, b"read-only app items are not dispatchable",
                                  "text/plain")
            root = roots[repo]
            try:
                items = plans.scan(root, repo)
            except (OSError, ValueError) as exc:
                return self._send(500, str(exc).encode("utf-8"), "text/plain")
            target = next((i for i in items if i.id == item_id), None)
            if target is None:
                return self._send(404, b"no such plan item", "text/plain")
            if not target.dispatchable:
                return self._send(400, b"item is not dispatchable", "text/plain")
            if target.done:
                return self._send(400, b"item is already done", "text/plain")
            if not (root / "gradlew").is_file():
                return self._send(400, b"no gradlew for this app", "text/plain")
            if not ensure_service():
                return self._send(503, b"OpenCode service unavailable", "text/plain")
            with _DISPATCH_LOCK:
                if repo in _busy_repos():
                    return self._send(409, f"{repo}: a batch is already active".encode(), "text/plain")
                existing = next((t for t in load_queue(repo)
                                 if t.finding_id == target.id or t.id == target.id),
                                None)
                if existing is not None and existing.status in ("done", "rejected"):
                    return self._send(
                        409, f"cannot re-run terminal plan task ({existing.status})".encode(),
                        "text/plain")
                if existing is not None and existing.status != "pending":
                    # A stale in_progress row with no live batch would never be
                    # picked up again; treat the explicit dispatch as the retry.
                    advance(repo, existing.id, "pending", attempts=0)
                # fabricate finding and sync
                finding = Finding(
                    id=target.id, repo=repo, rule_id=dispatch.PLAN_TASK_RULE,
                    section="plan", severity="S3", summary=target.title,
                    evidence=(Evidence("plan_file", target.source_path, target.detail),),
                    detail=target.detail)
                sync_repo(repo, [finding])
                tasks = load_queue(repo)
                task_id = next((t.id for t in tasks if t.finding_id == target.id), None)
                if task_id is None:
                    return self._send(500, b"failed to queue plan task", "text/plain")
                pending = [task_id]
                b = batch_mod.new_batch(repo, pending, _now(), origin="manual")
                batch_mod.save(b)
            return self._json(202, {"batch": b.id, "tasks": len(pending),
                                    "task_id": task_id,
                                    "waiting": _session_count() >= reg.max_concurrent})

        if path == "/api/plans/triage":
            try:
                payload = json.loads(self.rfile.read(
                    int(self.headers.get("Content-Length", "0"))) or b"{}")
            except ValueError:
                return self._send(400, b"unparseable body", "text/plain")
            repo = str(payload.get("repo", ""))
            item_id = str(payload.get("item_id", ""))
            reg = _registry()
            roots = _plans_roots()
            if repo not in roots:
                return self._send(400, b"unknown repo", "text/plain")
            if repo not in reg.names():
                return self._send(400, b"read-only app items are not triageable",
                                  "text/plain")
            try:
                items = plans.scan(roots[repo], repo)
            except (OSError, ValueError) as exc:
                return self._send(500, str(exc).encode("utf-8"), "text/plain")
            target = next((i for i in items if i.id == item_id), None)
            if target is None:
                return self._send(404, b"no such plan item", "text/plain")
            if not target.triageable:
                return self._send(400, b"item is not triageable", "text/plain")
            if target.done:
                return self._send(400, b"item is already done", "text/plain")
            try:
                with _PROPOSALS_LOCK:
                    existing = proposals.load(repo)
                    prop = next((p for p in existing
                                 if p.promote_reason == target.id), None)
                    if prop is None:
                        pid = proposals.make_id(repo, target.title)
                        if any(p.id == pid for p in existing):
                            pid = proposals.make_id(
                                repo, f"{target.title} {target.id}")
                        prop = proposals.Proposal(
                            id=pid, repo=repo, title=target.title,
                            argument=f"{target.detail}\n\nFrom {target.source_path}:"
                                     f"{target.line_no}",
                            refs=(), source="handover", priority="S3",
                            status="open", promote_reason=target.id,
                            created=_now(), updated=_now())
                        existing.append(prop)
                        proposals.save(repo, existing)
            except ValueError as exc:
                return self._send(400, str(exc).encode("utf-8"), "text/plain")
            return self._json(200, {"proposal_id": prop.id,
                                    "proposal_status": prop.status})

        if path == "/api/plans/checklist":
            try:
                payload = json.loads(self.rfile.read(
                    int(self.headers.get("Content-Length", "0"))) or b"{}")
            except ValueError:
                return self._send(400, b"unparseable body", "text/plain")
            repo = str(payload.get("repo", ""))
            item_id = str(payload.get("item_id", ""))
            done = bool(payload.get("done", False))
            roots = _plans_roots()
            if repo not in roots:
                return self._send(400, b"unknown repo", "text/plain")
            root = roots[repo]
            try:
                items = plans.scan(root, repo)
            except (OSError, ValueError) as exc:
                return self._send(500, str(exc).encode("utf-8"), "text/plain")
            if not plans.mark_done(root, item_id, items, done):
                return self._send(404, b"no such plan item", "text/plain")
            return self._json(200, {"ok": True, "done": done})

        if path == "/api/plans/refresh":
            plans.invalidate_cache()
            try:
                scan = _plans_scan()
            except (OSError, ValueError) as exc:
                return self._send(500, str(exc).encode("utf-8"), "text/plain")
            return self._json(200, {"ok": True,
                                    "repos": len(scan),
                                    "items": sum(len(v) for v in scan.values())})

        if path == "/api/budget":
            payload, refusal = self._json_body()
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            cfg = budget.load_config()
            # Update fields provided.
            fields = {}
            for k in ("period", "proposal_cap", "cost_cap_usd",
                      "device_minutes_cap", "auto_approve_threshold",
                      "run_day", "run_hour_utc"):
                if k in payload:
                    fields[k] = payload[k]
            if fields:
                cfg = dataclasses.replace(cfg, **fields)
                budget.save_config(cfg)
            return self._json(200, {"config": dataclasses.asdict(cfg)})

        if path == "/api/budget/run":
            guard = lambda: _probes_active() > 0
            try:
                run = budget.run_once(_registry(), guard=guard)
            except ValueError as exc:
                return self._send(409, str(exc).encode("utf-8"), "text/plain")
            return self._json(202, {"run": run})

        if path == "/api/autopilot":
            payload, refusal = self._json_body()
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            with _MODEL_LOCK:
                try:
                    autopilot.update_config(payload)
                except (OSError, ValueError) as exc:
                    return self._send(400, str(exc).encode("utf-8"), "text/plain")
            return self._json(200, _autopilot_payload())

        if path == "/api/models":
            payload, refusal = self._json_body()
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            has_model = "model" in payload
            has_reviewer = "reviewer_model" in payload
            has_classifier = "classifier_model" in payload
            has_free_pool = "free_pool" in payload
            has_fp_mode = "free_pool_mode" in payload
            has_fp_exclude = "free_pool_exclude" in payload
            has_fp_providers = "free_pool_providers" in payload
            has_clear_cd = "clear_cooldowns" in payload
            if not any((has_model, has_reviewer, has_classifier, has_free_pool,
                        has_fp_mode, has_fp_exclude, has_fp_providers, has_clear_cd)):
                return self._send(
                    400,
                    b"model, reviewer_model, classifier_model, free_pool, or free_pool settings required",
                    "text/plain",
                )

            to_validate: list[tuple[str, dict]] = []
            model_val = ""
            reviewer_val: str | None = None
            classifier_val: str | None = None
            free_pool_vals: list[str] = []
            try:
                if has_model:
                    m_ref = registry.parse_model(payload.get("model"))
                    model_val = registry.format_model(m_ref)
                    to_validate.append((model_val, m_ref))
                if has_reviewer:
                    raw_rev = payload.get("reviewer_model")
                    if raw_rev is None or (isinstance(raw_rev, str) and not raw_rev.strip()):
                        reviewer_val = ""
                    else:
                        r_ref = registry.parse_model(raw_rev)
                        reviewer_val = registry.format_model(r_ref)
                        to_validate.append((reviewer_val, r_ref))
                if has_classifier:
                    raw_clf = payload.get("classifier_model")
                    if raw_clf is None or (isinstance(raw_clf, str) and not raw_clf.strip()):
                        classifier_val = ""
                    else:
                        c_ref = registry.parse_model(raw_clf)
                        classifier_val = registry.format_model(c_ref)
                        to_validate.append((classifier_val, c_ref))
                if has_free_pool:
                    raw_pool = payload.get("free_pool")
                    if raw_pool is None:
                        free_pool_vals = []
                    elif isinstance(raw_pool, list):
                        for item in raw_pool:
                            f_ref = registry.parse_model(item)
                            f_val = registry.format_model(f_ref)
                            free_pool_vals.append(f_val)
                            to_validate.append((f_val, f_ref))
                    else:
                        raise ValueError("free_pool must be a list of model strings")
            except ValueError as exc:
                return self._send(400, str(exc).encode("utf-8"), "text/plain")

            if to_validate:
                import opencode_client
                try:
                    models = client().models()
                except (opencode_client.ServiceUnavailable,
                        opencode_client.ServiceError, OSError,
                        ValueError) as exc:
                    return self._send(
                        503,
                        f"OpenCode model list unavailable: {exc}".encode("utf-8"),
                        "text/plain")
                for value, ref in to_validate:
                    row = _model_row(models, ref)
                    if row is None:
                        return self._send(400, f"unknown model: {value}".encode(),
                                          "text/plain")
                    if (row.get("status") not in (None, "active")
                            or row.get("enabled") is False):
                        return self._send(
                            400, f"model is not active: {value}".encode(), "text/plain")
                    if not (row.get("capabilities") or {}).get("tools"):
                        return self._send(
                            400, f"model cannot use tools: {value}".encode(),
                            "text/plain")
                    variant = str(ref.get("variant") or "")
                    if variant and variant not in _model_variants(row):
                        base = value.partition("#")[0]
                        return self._send(
                            400,
                            f"unknown variant {variant!r} for {base}".encode(),
                            "text/plain")
            with _MODEL_LOCK:
                try:
                    if has_model:
                        registry.save_model(model_val)
                    if has_reviewer:
                        registry.save_reviewer_model(reviewer_val)
                    if has_classifier:
                        registry.save_classifier_model(classifier_val)
                    if has_free_pool:
                        registry.save_free_pool(free_pool_vals)
                    if has_fp_mode or has_fp_providers or has_fp_exclude:
                        registry.save_free_pool_settings(
                            mode=payload.get("free_pool_mode") if has_fp_mode else None,
                            providers=payload.get("free_pool_providers") if has_fp_providers else None,
                            exclude=payload.get("free_pool_exclude") if has_fp_exclude else None,
                        )
                    if has_clear_cd:
                        val_cd = payload.get("clear_cooldowns")
                        if val_cd is True:
                            model_pool.clear_cooldown(None)
                        elif isinstance(val_cd, str) and val_cd.strip():
                            model_pool.clear_cooldown(val_cd.strip())
                    fresh = _registry()
                    if (has_fp_mode or has_fp_providers) and fresh.free_pool_mode == "auto":
                        try:
                            c_sync = safe_client()
                            if c_sync is not None:
                                model_pool.sync_discovered_pool(
                                    c_sync.models(), providers=fresh.free_pool_providers,
                                )
                        except Exception:                 # noqa: BLE001
                            pass
                except (OSError, ValueError) as exc:
                    return self._send(400, str(exc).encode("utf-8"),
                                      "text/plain")
            eff = model_pool.effective_free_pool(fresh)
            disc = model_pool.cached_discovered_pool()
            status_pool = disc if (fresh.free_pool_mode == "auto" and disc) else eff
            return self._json(200, {
                "model": registry.format_model(fresh.model),
                "reviewer_model": registry.format_model(fresh.reviewer_model),
                "classifier_model": registry.format_model(fresh.classifier_model),
                "free_pool": [registry.format_model(m) for m in eff],
                "free_pool_mode": fresh.free_pool_mode,
                "free_pool_providers": list(fresh.free_pool_providers),
                "free_pool_exclude": list(fresh.free_pool_exclude),
                "free_pool_discovered": [registry.format_model(m) for m in disc],
                "free_pool_status": model_pool.pool_status(status_pool),
            })

        if path == "/api/probes/start":
            try:
                payload = json.loads(self.rfile.read(
                    int(self.headers.get("Content-Length", "0"))) or b"{}")
            except ValueError:
                return self._send(400, b"unparseable body", "text/plain")
            if not isinstance(payload, dict):
                return self._send(400, b"body must be an object", "text/plain")
            repo = str(payload.get("repo", ""))
            reg = _registry()
            if repo not in reg.names():
                return self._send(404, b"unknown repo", "text/plain")
            if not ensure_service():
                return self._send(503, b"OpenCode service unavailable", "text/plain")
            import emu_gate
            import opencode_client
            # Check-and-start is one step: two POSTs racing the same app, or
            # one device under two apps, must not both create sessions.
            with _PROBE_LOCK:
                active = probe.active_for(repo)
                if active is not None:
                    return self._send(409, f"{repo}: a probe is already "
                                          f"{active.status}".encode(), "text/plain")
                override = str(payload.get("serial", "")) or _PROBE_SERIAL
                serial = probe.serial_for(repo, reg, override)
                emu_serial = probe.DEFAULT_SERIAL
                blocker = _probe_serial_in_use(serial, reg, override)
                if blocker:
                    return self._send(
                        409, f"{repo}: {blocker} is already probing "
                             f"{serial}".encode(), "text/plain")
                if _INSTALL_JOB["id"]:
                    return self._send(409, f"{repo}: done working is running "
                                          f"({_INSTALL_JOB['id']})".encode(),
                                      "text/plain")
                reason = _repo_busy_reason(repo)
                if reason:
                    return self._send(409, f"{repo}: {reason}; probe not "
                                          f"started".encode(), "text/plain")
                entry = reg.apps[repo]
                if not entry.package:
                    return self._send(409, f"{repo}: no package in the "
                                          f"registry".encode(), "text/plain")
                app_path = app_root(repo)
                pkg = registry.debug_package(entry.package)
                fell_back = False
                emu_locked = False
                if serial == emu_serial:
                    if not emu_gate.EMU_LOCK.acquire(blocking=False):
                        return self._send(
                            409, f"{repo}: {emu_serial} is busy with another "
                                 f"emulator walk".encode(), "text/plain")
                    emu_locked = True
                try:
                    try:
                        pf = probe_preflight(repo, app_path, pkg, serial)
                    except DeviceRefusal as exc:
                        can_fallback = (
                            (not override and serial != emu_serial)
                            or serial == emu_serial
                        )
                        if not can_fallback:
                            return self._send(
                                503, f"probe pre-flight failed: {exc}".encode(),
                                "text/plain")
                        if serial != emu_serial:
                            blocker = _probe_serial_in_use(emu_serial, reg, "")
                            if blocker:
                                return self._send(
                                    409, f"{repo}: handset unavailable and "
                                         f"{blocker} is already probing "
                                         f"{emu_serial}".encode(), "text/plain")
                            if not emu_gate.EMU_LOCK.acquire(blocking=False):
                                return self._send(
                                    409, f"{repo}: handset unavailable and "
                                         f"{emu_serial} is busy with another "
                                         f"emulator walk".encode(), "text/plain")
                            emu_locked = True
                            serial = emu_serial
                            fell_back = True
                        try:
                            ensure_probe_emulator(serial)
                            pf = probe_preflight(repo, app_path, pkg, serial)
                        except (DeviceRefusal, DeviceError, OSError, ValueError) as emu_exc:
                            prefix = (
                                "probe pre-flight failed (handset unavailable; "
                                "emulator fallback failed): "
                                if fell_back else "probe pre-flight failed: "
                            )
                            return self._send(
                                503, f"{prefix}{emu_exc}".encode(), "text/plain")
                    except (OSError, ValueError) as exc:
                        return self._send(503, f"probe pre-flight failed: "
                                              f"{exc}".encode(), "text/plain")
                    if not pf.ok:
                        return self._send(503, f"probe pre-flight failed: "
                                              f"{pf.note}".encode(), "text/plain")
                    try:
                        p = probe.start(repo, serial, client(), reg.model,
                                        probe.new_run_dir(repo), app_path, pkg,
                                        pf.build_sha)
                    except (opencode_client.ServiceError,
                            opencode_client.ServiceUnavailable, OSError, ValueError) as exc:
                        return self._send(503, f"probe failed to start: {exc}".encode(),
                                          "text/plain")
                    _ACTIVE_PROBE_SERIALS[p.id] = serial
                finally:
                    if emu_locked:
                        emu_gate.EMU_LOCK.release()
            return self._json(202, {
                "probe": p.id, "serial": serial, "fallback": fell_back,
            })

        if path == "/api/device/done-working":
            reg = _registry()
            with _DEVICE_LOCK:
                if _INSTALL_JOB["id"]:
                    return self._send(409, b"done working is already running",
                                      "text/plain")
                # _PROBE_LOCK is what makes this exclusive with a probe
                # start: probes/start holds it across its whole pre-flight,
                # so a probe mid-build blocks here until its record exists
                # and the check below then refuses it; and holding it across
                # this check keeps a probe start from beginning its
                # pre-flight beside a job's own check-and-start. Lock order:
                # always _DEVICE_LOCK then _PROBE_LOCK; probes/start never
                # takes _DEVICE_LOCK, so the two cannot deadlock.
                with _PROBE_LOCK:
                    for p in _probes_or_warn():
                        if p.status in ("running", "parked"):
                            return self._send(
                                409, f"{p.app}: a probe is {p.status}; nothing "
                                     f"was started".encode(), "text/plain")
                    for name in reg.names():
                        try:
                            device_for(name)
                        except (DeviceRefusal, OSError, ValueError) as exc:
                            return self._send(409, f"no device: {exc}".encode(),
                                              "text/plain")
                    job = install.new_job(total=2 * len(reg.names()))
                    _INSTALL_JOB["id"] = job.id
                    apps = [reg.apps[n] for n in reg.names()]
                    threading.Thread(target=_done_working_bg, args=(job, apps),
                                     daemon=True).start()
            return self._json(202, {"job": job.id})

        if path == "/api/critiques/start":
            try:
                payload = json.loads(self.rfile.read(
                    int(self.headers.get("Content-Length", "0"))) or b"{}")
            except ValueError:
                return self._send(400, b"unparseable body", "text/plain")
            repo = str(payload.get("repo", ""))
            reg = _registry()
            if repo not in reg.names():
                return self._send(400, b"unknown repo", "text/plain")
            if not ensure_service():
                return self._send(503, b"OpenCode service unavailable", "text/plain")
            active = critique.active_for(repo)
            if active is not None:
                return self._send(409, f"{repo}: a critique is already "
                                      f"{active.status}".encode(), "text/plain")
            # A landing claim or active batch owns the repo: a critique
            # session has shell and external_directory access, so one started
            # now could alter the tree being merged and gated. Locking makes
            # the busy read one step; the start itself still happens outside
            # the lock, so the guard stays best-effort, not a claim. A
            # critique is user-initiated: it is never refused by the session
            # cap (it still counts toward it, pausing batch starts while it
            # runs).
            with _DISPATCH_LOCK:
                if repo in _busy_repos():
                    return self._send(
                        409, f"{repo}: a run is active for this repo".encode(),
                        "text/plain")
            latest = _latest_bundle(repo)
            if latest is None:
                return self._send(400, f"{repo}: no run bundle to critique"
                                  .encode(), "text/plain")
            rid, bundle = latest
            routes: dict[str, int] = {}
            for s in bundle.shots:
                routes[s.route] = routes.get(s.route, 0) + 1
            import opencode_client
            c = None
            tried_free: set[str] = set()
            crit_ref, crit_tier = model_pool.resolve_for_role(
                reg, "critique", allow_paid_fallback=True,
            )
            while True:
                try:
                    c = critique.start(
                        repo, reg.path(repo), rid,
                        [s.name for s in bundle.shots], routes,
                        client(), crit_ref,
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
                    return self._send(503, f"critique failed to start: {exc}".encode(),
                                      "text/plain")
                except (opencode_client.ServiceUnavailable, OSError, ValueError) as exc:
                    return self._send(503, f"critique failed to start: {exc}".encode(),
                                      "text/plain")
            return self._json(202, {"critique": c.id})

        m = _PROPOSAL_ACTION_RE.match(path)
        if m:
            proposal_id = unquote(m.group(1))
            action = m.group(2)
            reason = ""
            if action in ("deny", "promote"):
                try:
                    payload = json.loads(self.rfile.read(
                        int(self.headers.get("Content-Length", "0"))) or b"{}")
                except ValueError:
                    return self._send(400, b"unparseable body", "text/plain")
                reason = str(payload.get("reason", "")).strip()
                if action == "deny" and not reason:
                    return self._send(400, b"deny requires a reason", "text/plain")
            # Ids are `repo:proposal:<digest>`; the prefix names the store.
            repo = _proposal_store_repo(proposal_id)
            if repo not in _registry().names():
                return self._send(404, b"no such proposal", "text/plain")
            try:
                # The lookup rides inside the lock with the mark: a concurrent
                # ingestion must not hand the queued finding pre-merge refs
                # while the card keeps the merged ones.
                with _PROPOSALS_LOCK:
                    found = next((p for p in proposals.load(repo)
                                  if p.id == proposal_id), None)
                    if found is None:
                        return self._send(404, b"no such proposal", "text/plain")
                    if action == "approve":
                        if found.status == "parked-low-value":
                            raise ValueError(
                                "proposals: promote before approving a "
                                "parked-low-value proposal")
                        task_id = approve_proposal(found)
                        proposals.mark(repo, proposal_id, status="approved",
                                       task_id=task_id, approved_by="manual",
                                       updated=_now())
                    elif action == "promote":
                        proposals.mark(repo, proposal_id,
                                       status="open", promote_reason=reason,
                                       updated=_now())
                    else:
                        proposals.mark(repo, proposal_id, status="denied",
                                       deny_reason=reason, updated=_now())
                        if (found.source == "propagation"
                                and (found.promote_reason or "").startswith("pattern:")):
                            pkey = found.promote_reason.split(":", 1)[1]
                            try:
                                patterns.deny(
                                    pkey, repo, reason,
                                    total_siblings=max(1, len(_registry().names()) - 1),
                                )
                            except ValueError:
                                pass
            except ValueError as exc:
                return self._send(400, str(exc).encode("utf-8"), "text/plain")
            if action == "approve":
                return self._json(202, {"task": task_id})
            return self._json(200, {"ok": True})

        m = _ANSWER_RE.match(path)
        if m:
            bid, task_id = m.groups()
            task_id = unquote(task_id)
            if not _SAFE.match(bid):
                return self._send(400, b"bad path", "text/plain")
            payload, refusal = self._json_body()
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            entry, refusal = _live_entry(bid, task_id)
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            resp, refusal = _answer_payload(entry.session_id, payload)
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            return self._json(200, resp)

        m = _CRITIQUE_ANSWER_RE.match(path)
        if m:
            payload, refusal = self._json_body()
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            c, refusal = _critique_for_live(m.group(1))
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            resp, refusal = _answer_payload(c.session_id, payload)
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            # Record the unblock: the question is the next park (unlikely this
            # instant) or None, and the poll tick settles the status. Reload
            # after the snapshot so a tick's concurrent update is not
            # clobbered by the copy loaded before the answer. If the record
            # was deleted in that window, the reply has still landed: report
            # that success and skip the record write rather than 500.
            question = _next_question(c.session_id)
            try:
                fresh = critique.load(c.id)
            except ValueError:
                return self._json(200, resp)
            critique.replace_and_save(fresh, question=question)
            return self._json(200, resp)

        m = _PROBE_ANSWER_RE.match(path)
        if m:
            payload, refusal = self._json_body()
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            p, refusal = _probe_for_live(m.group(1))
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            resp, refusal = _answer_payload(p.session_id, payload)
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            # Record the unblock: the question is the next park (unlikely this
            # instant) or None, and the poll tick settles the status. Reload
            # after the snapshot so a tick's concurrent update is not
            # clobbered by the copy loaded before the answer. If the record
            # was deleted in that window, the reply has still landed: report
            # that success and skip the record write rather than 500.
            question = _next_question(p.session_id)
            try:
                fresh = probe.load(p.id)
            except ValueError:
                return self._json(200, resp)
            probe.replace_and_save(fresh, question=question)
            return self._json(200, resp)

        m = _REPAIR_ANSWER_RE.match(path)
        if m:
            payload, refusal = self._json_body()
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            r, refusal = _repair_for_live(m.group(1))
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            resp, refusal = _answer_payload(r.session_id, payload)
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            # Record the unblock: the question is the next park (unlikely this
            # instant) or None, and the poll tick settles the status. Reload
            # after the snapshot so a tick's concurrent update is not
            # clobbered by the copy loaded before the answer. If the record
            # was deleted in that window, the reply has still landed: report
            # that success and skip the record write rather than 500.
            question = _next_question(r.session_id)
            try:
                fresh = repair.load(r.id)
            except ValueError:
                return self._json(200, resp)
            repair.replace_and_save(fresh, question=question)
            return self._json(200, resp)

        m = _ABORT_RE.match(path)
        if m:
            bid, task_id = m.groups()
            task_id = unquote(task_id)
            try:
                b = batch_mod.load(bid)
            except ValueError:
                return self._send(404, b"no such batch", "text/plain")
            if not any(e.task_id == task_id for e in b.entries):
                return self._send(404, b"no such task", "text/plain")
            try:
                root = app_root(b.repo)
            except ValueError:
                return self._send(404, b"no such repo", "text/plain")
            dispatch.abort_entry(bid, task_id, client(), root)
            return self._json(200, {"ok": True})

        m = _REPO_SUMMARY_RE.match(path)
        if m:
            repo = m.group(1)
            if not _SAFE.match(repo) or repo not in _registry().names():
                return self._send(404, b"no such repo", "text/plain")
            payload, refusal = self._json_body()
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            force = bool(payload.get("force"))
            # Check, save and start are one step: two racing POSTs must not
            # start two DeepSeek calls. The save is what the second POST sees.
            with _SUMMARY_LOCK:
                try:
                    record, text = _summary_record(repo)
                except ValueError as exc:
                    return self._send(400, str(exc).encode("utf-8"),
                                      "text/plain")
                if record is not None and record.status == "ready" \
                        and not force:
                    return self._json(200, dataclasses.asdict(record))
                if record is not None and record.status == "generating":
                    return self._json(202, dataclasses.asdict(record))
                if not _has_commits(text):
                    return self._send(404, b"nothing to summarise",
                                      "text/plain")
                if not ensure_service():
                    return self._send(
                        503,
                        b"OpenCode service unavailable",
                        "text/plain")
                commits = landing.pending_commits(app_root(repo))
                shas, subjects, tasks, gate, source = _summary_facts(repo,
                                                                     commits)
                provenance = summaries.provenance_for(repo, shas, gate,
                                                      source)
                model = registry.format_model(_registry().model) or "executor"
                generating = summaries.Summary(
                    repo=repo, shas=tuple(shas),
                    diff_sha256=summaries.diff_sha(text),
                    status="generating", text=None, provenance=provenance,
                    meta={"model": model, "generated_at": None,
                          "bytes_sent": len(text[:summaries.MAX_DIFF_CHARS]
                                            .encode("utf-8")),
                          "truncated": len(text) > summaries.MAX_DIFF_CHARS},
                    error=None, started_at=_now())
                summaries.save(generating)
                threading.Thread(
                    target=_summary_bg,
                    args=(repo, text, shas, subjects, tasks, provenance),
                    daemon=True).start()
            return self._json(202, dataclasses.asdict(generating))

        m = _REPO_REPAIR_RE.match(path)
        if m:
            # The Landing page's Fix button: start one repair session from
            # the latest failed landing. No request body is read, so
            # responses are 404 (unknown repo), 409 (claim held, repo busy,
            # or no repairable failure) and 503 (service down) only.
            repo = m.group(1)
            if not _SAFE.match(repo) or repo not in _registry().names():
                return self._send(404, b"no such repo", "text/plain")
            if not ensure_service():
                return self._send(503, b"OpenCode service unavailable",
                                  "text/plain")
            with _DISPATCH_LOCK:
                active = repair.active_for(repo)
                if active is not None or repo in _REPAIR_STARTING:
                    return self._send(
                        409, f"{repo}: a repair is already running".encode(),
                        "text/plain")
                reason = _action_busy_reason(repo)
                if reason is not None:
                    return self._send(
                        409, f"{repo}: {reason}".encode(),
                        "text/plain")
                latest = landing.latest_for(repo)
                if latest is None or not repair.repairable(latest):
                    return self._send(
                        409, f"{repo}: no repairable failed landing".encode(),
                        "text/plain")
                _REPAIR_STARTING.add(repo)
            try:
                p = app_root(repo)
                # The tree, the branch and the base are the landing's own
                # preconditions: a repair edits exactly what a land would merge.
                try:
                    landing.preconditions(repo, p)
                except Refusal as exc:
                    return self._send(409, str(exc).encode("utf-8"),
                                      "text/plain")
                import opencode_client
                try:
                    r = repair.start(repo, p, latest, client(), _registry().model,
                                     repair.REPAIR_PERMISSIONS)
                except (opencode_client.ServiceError,
                        opencode_client.ServiceUnavailable,
                        OSError, ValueError) as exc:
                    return self._send(
                        503, f"repair failed to start: {exc}".encode(),
                        "text/plain")
                return self._json(202, {"repair": r.id})
            finally:
                _REPAIR_STARTING.discard(repo)

        m = _REPO_LAND_RE.match(path)
        if m:
            repo = m.group(1)
            if not _SAFE.match(repo) or repo not in _registry().names():
                return self._send(404, b"no such repo", "text/plain")
            raw_len = int(self.headers.get("Content-Length", "0") or 0)
            payload: dict = {}
            if raw_len > 0:
                try:
                    parsed = json.loads(self.rfile.read(raw_len) or b"{}")
                except ValueError:
                    return self._send(400, b"unparseable body", "text/plain")
                if not isinstance(parsed, dict):
                    return self._send(400, b"unparseable body", "text/plain")
                payload = parsed
            approve_sig = bool(payload.get("approve_significant"))
            retry_auto = bool(payload.get("retry_autoland"))
            p = app_root(repo)

            if approve_sig or retry_auto:
                reg = _registry()
                entry = reg.apps.get(repo)
                if entry is None or not entry.package:
                    return self._send(409, f"{repo}: no package in the registry".encode(),
                                      "text/plain")
                if not ensure_service():
                    return self._send(503, b"OpenCode service unavailable", "text/plain")
                with _DISPATCH_LOCK:
                    if repo in _LANDING or repo in _AUTOLAND_WAITING:
                        return self._send(409, b"a landing is already running",
                                          "text/plain")
                    reason = _action_busy_reason(repo)
                    if reason is not None:
                        return self._send(409, reason.encode(),
                                          "text/plain")
                    try:
                        base, from_branch, _ = landing.preconditions(repo, p)
                        active = landing.active_pending_commits(repo, p)
                        if not active:
                            raise Refusal(f"{repo}: nothing active to land on {base}")
                        work_tip = landing.ref_sha(p, landing.WORK_BRANCH, short=True)
                    except Refusal as exc:
                        return self._send(409, str(exc).encode("utf-8"), "text/plain")
                    lineage = landing.lineage_for(active)
                    if retry_auto:
                        landing.reset_lineage_repairs(repo, lineage)
                    record = _enqueue_autoland(
                        repo, p, base, from_branch, active, work_tip,
                        approve_significant_tip=work_tip if approve_sig else "",
                    )
                return self._json(202, {"landing": record.id, "mode": "auto"})

            with _DISPATCH_LOCK:
                if repo in _LANDING or repo in _AUTOLAND_WAITING:
                    return self._send(409, b"a landing is already running",
                                      "text/plain")
                if repo in _busy_repos() or _active_critique(repo):
                    return self._send(409, b"a run is active for this repo",
                                      "text/plain")
                try:
                    base, from_branch, commits = landing.preconditions(repo, p)
                except Refusal as exc:
                    return self._send(409, str(exc).encode("utf-8"),
                                      "text/plain")
                record = landing.new_record(repo, base, from_branch,
                                            landing.ref_sha(p, base), commits)
                _LANDING.add(repo)
            try:
                threading.Thread(target=_land_bg, args=(record,),
                                 daemon=True).start()
            except Exception as exc:                       # noqa: BLE001
                _LANDING.discard(repo)
                try:
                    landing.finish(record, "failed",
                                   f"could not start the landing: "
                                   f"{type(exc).__name__}: {exc}")
                except OSError:
                    pass
                return self._send(
                    503, f"could not start the landing: {exc}".encode("utf-8"),
                    "text/plain")
            return self._json(202, {"landing": record.id})

        m = _REPO_DISCARD_BRANCH_RE.match(path)
        if m:
            repo = m.group(1)
            reg = _registry()
            if not _SAFE.match(repo) or repo not in reg.names():
                return self._send(404, b"no such repo", "text/plain")
            with _DISPATCH_LOCK:
                reason = _action_busy_reason(repo)
                if reason is not None:
                    return self._send(
                        409, f"{repo}: {reason}".encode(),
                        "text/plain")
                _LANDING.add(repo)
            try:
                root = app_root(repo)
                entry = reg.apps.get(repo)
                pkg = entry.package if entry is not None else ""
                try:
                    commits_before = landing.active_pending_commits(repo, root)
                    rec, active_shas = landing.discard_branch(
                        repo, root, release_pkg=pkg
                    )
                except Refusal as exc:
                    return self._send(409, str(exc).encode("utf-8"), "text/plain")
                for tid in _tasks_for_shas(repo, active_shas, commits=commits_before):
                    advance(repo, tid, "rejected")
                _PENDING_CACHE["at"] = 0.0
                return self._json(200, {"landing": dataclasses.asdict(rec),
                                        "discarded_commits": list(active_shas)})
            finally:
                _LANDING.discard(repo)

        m = _LANDING_UNDO_RE.match(path)
        if m:
            lid = m.group(1)
            try:
                target = landing.load(lid)
            except ValueError:
                return self._send(404, b"no such landing", "text/plain")
            repo = target.repo
            reg = _registry()
            if repo not in reg.names():
                return self._send(404, b"no such repo", "text/plain")
            with _DISPATCH_LOCK:
                reason = _action_busy_reason(repo)
                if reason is not None:
                    return self._send(
                        409, f"{repo}: {reason}".encode(),
                        "text/plain")
                _LANDING.add(repo)
            try:
                entry = reg.apps.get(repo)
                pkg = entry.package if entry is not None else ""
                try:
                    updated = landing.undo_landing(
                        lid, app_root(repo), prove_run, release_pkg=pkg
                    )
                except Refusal as exc:
                    return self._send(409, str(exc).encode("utf-8"), "text/plain")
                shas = [
                    str(c.get("sha", ""))
                    for c in updated.commits
                    if isinstance(c, dict) and c.get("sha")
                ]
                for tid in _tasks_for_shas(repo, shas, commits=updated.commits):
                    advance(repo, tid, "blocked")
                return self._json(200, {"landing": dataclasses.asdict(updated)})
            finally:
                _LANDING.discard(repo)

        m = _LANDING_PROPAGATE_RE.match(path)
        if m:
            lid = m.group(1)
            try:
                target = landing.load(lid)
            except ValueError:
                return self._send(404, b"no such landing", "text/plain")
            if target.status != "passed":
                return self._send(
                    409, f"landing {lid} is {target.status}, not passed".encode("utf-8"),
                    "text/plain",
                )
            payload, refusal = self._json_body()
            if refusal is not None:
                return self._send(*refusal, "text/plain")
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
                first_seen=_now(),
            ))
            with _PROPOSALS_LOCK:
                created = patterns.propagate(pat, _registry().names())
            return self._json(200, {"pattern": dataclasses.asdict(pat), "created": created})

        m = _PATTERN_RETIRE_RE.match(path)
        if m:
            key = m.group(1)
            try:
                pat = patterns.retire(key)
            except ValueError:
                return self._send(404, b"no such pattern", "text/plain")
            return self._json(200, {"pattern": dataclasses.asdict(pat)})

        m = _PATTERN_REPROPOSE_RE.match(path)
        if m:
            key, app = m.groups()
            if app not in _registry().names():
                return self._send(400, b"unknown repo", "text/plain")
            try:
                pat = patterns.clear_denial(key, app)
            except ValueError:
                return self._send(404, b"no such pattern", "text/plain")
            with _PROPOSALS_LOCK:
                created = patterns.propagate(pat, [app], reopen=True)
            return self._json(200, {"pattern": dataclasses.asdict(pat), "created": created})

        if path == "/api/factory/bootstrap":
            payload, refusal = self._json_body()
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            name = str(payload.get("name") or "").strip()
            serial = str(payload.get("serial") or "").strip()
            try:
                with _MODEL_LOCK:
                    res = factory.bootstrap_app(name, serial=serial)
                plans.invalidate_cache()
            except ValueError as exc:
                return self._send(400, str(exc).encode("utf-8"), "text/plain")
            except (subprocess.CalledProcessError, OSError) as exc:
                return self._send(500, str(exc).encode("utf-8"), "text/plain")
            return self._json(200, res)

        if path == "/api/factory/plan":
            payload, refusal = self._json_body()
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            repo = str(payload.get("repo") or "").strip()
            prompt = str(payload.get("prompt") or "").strip()
            queue_tasks = bool(payload.get("queue_tasks", True))
            reg = _registry()
            if repo not in reg.names():
                return self._send(400, b"unknown repo", "text/plain")
            if not prompt:
                return self._send(400, b"prompt is required", "text/plain")
            if not ensure_service():
                return self._send(503, b"OpenCode service unavailable", "text/plain")
            job = factory.plan_feature(
                repo, reg.path(repo), prompt, client(), reg.model,
                queue_tasks=queue_tasks,
            )
            plans.invalidate_cache()
            return self._json(200, {"job": dataclasses.asdict(job)})

        if path == "/api/field-notes/sync":
            payload, refusal = self._json_body()
            if refusal is not None:
                return self._send(*refusal, "text/plain")
            reg = _registry()
            if payload.get("all"):
                wm = fieldnotes.mark_synced(all_repos=True, repos=reg.names())
                return self._json(200, {"ok": True, "watermarks": wm})
            repo = str(payload.get("repo", "")).strip()
            if not repo or repo not in reg.names():
                return self._send(400, b"unknown repo", "text/plain")
            wm = fieldnotes.mark_synced(repo=repo)
            return self._json(200, {"ok": True, "watermarks": wm})

        m = _REPO_REVERT_RE.match(path)
        if m:
            repo = m.group(1)
            if not _SAFE.match(repo) or repo not in _registry().names():
                return self._send(404, b"no such repo", "text/plain")
            try:
                payload = json.loads(self.rfile.read(
                    int(self.headers.get("Content-Length", "0"))) or b"{}")
            except ValueError:
                return self._send(400, b"unparseable body", "text/plain")
            sha = str(payload.get("sha", "")).strip()
            if not _SHA_RE.match(sha):
                return self._send(400, b"blank or malformed sha", "text/plain")
            # The revert is fast and synchronous, so it runs under the lock:
            # a dispatch or a second discard cannot slip between the busy
            # check and the branch write. No session starts here.
            with _DISPATCH_LOCK:
                if repo in _busy_repos():
                    return self._send(
                        409, f"{repo}: a run is active for this repo".encode(),
                        "text/plain")
                try:
                    rec = landing.revert_commit(repo, app_root(repo), sha)
                except Refusal as exc:
                    return self._send(409, str(exc).encode("utf-8"),
                                      "text/plain")
                if rec.status != "reverted":
                    # The fix is still on the branch and its task is still
                    # pending; the conflict note is the answer, not a 200.
                    return self._send(409, rec.note.encode("utf-8"),
                                      "text/plain")
                # The discarded fix's task is finished. The batch entry is
                # the link back; an exact commit sha wins over either short
                # form, whichever batch came first.
                exact = ""
                loose = ""
                for bid in batch_mod.list_batches():
                    try:
                        b = batch_mod.load(bid)
                    except ValueError:
                        continue
                    if b.repo != repo:
                        continue
                    for e in b.entries:
                        proof = e.proof if isinstance(e.proof, dict) else {}
                        commit = str(proof.get("commit") or "")
                        if not commit:
                            continue
                        if commit == sha:
                            exact = exact or e.task_id
                        elif commit.startswith(sha) or sha.startswith(commit):
                            loose = loose or e.task_id
                task_id = exact or loose
                if task_id:
                    advance(repo, task_id, "rejected")
            return self._json(200, {"revert": dataclasses.asdict(rec)})

        m = _DEC_RE.match(path)
        if not m:
            return self._send(404, b"not found", "text/plain")
        rid = m.group(1)
        root = appstate.RUNS_DIR / rid
        if not root.is_dir():
            return self._send(404, b"no such run", "text/plain")
        try:
            b = read_bundle(root)
        except ValueError as exc:
            return self._send(400, str(exc).encode("utf-8"), "text/plain")
        try:
            n = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._send(400, b"unparseable body", "text/plain")

        req_shot_id = payload.get("shot_id")
        try:
            shot = next(s for s in b.shots if shot_id(rid, s) == req_shot_id)
        except StopIteration:
            # Check if it's a removed shot from the previous bundle.
            shot = None
            prev = _previous_bundle(rid)
            if prev is not None:
                for s in prev.shots:
                    if shot_id(rid, s) == req_shot_id:
                        shot = s
                        break
            if shot is None:
                return self._send(400, b"unknown shot_id", "text/plain")
        try:
            d = make_decision(
                shot_id=shot_id(rid, shot), run_id=rid, app=b.meta.app,
                route=shot.route, kind=str(payload.get("kind", "")),
                note=str(payload.get("note", "")), at=_now(),
                target_finding_id=payload.get("target_finding_id"),
            )
        except ValueError as exc:
            return self._send(400, str(exc).encode("utf-8"), "text/plain")
        DecisionStore(rid).put(d)
        return self._json(200, {"ok": True, "kind": d.kind})

    # ---- helpers ---------------------------------------------------------
    def _file(self, path: Path, ctype: str):
        if not path.is_file():
            return self._send(404, b"not found", "text/plain")
        # Never cache static assets: the dashboard ships frequent small fixes
        # and a stale plans.js is what made the page look blank.
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(path.stat().st_size))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.end_headers()
        self.wfile.write(path.read_bytes())


def _previous_bundle(rid: str):
    """Previous bundle of the same app, by started time (tiebreak: name).

    Filters by meta.app to avoid cross-app diffs, and orders by meta.started
    so that lexicographic run-name traps (e.g. run-11 < run-2) cannot pick
    a successor as predecessor.
    """
    try:
        cur = read_bundle(appstate.RUNS_DIR / rid)
    except ValueError:
        return None
    candidates = []
    for i in _run_ids():
        if i == rid:
            continue
        try:
            b = read_bundle(appstate.RUNS_DIR / i)
        except ValueError:
            continue
        if b.meta.app == cur.meta.app:
            candidates.append((b.meta.started, i, b))
    if not candidates:
        return None
    # Only those that started before the current run.
    candidates = [(s, n, b) for s, n, b in candidates if (s, n) < (cur.meta.started, rid)]
    if not candidates:
        return None
    candidates.sort()
    return candidates[-1][2]


def _now() -> str:
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _entry_summary(e) -> dict:
    """The compact per-entry state the Queue renders without a detail fetch."""
    return {"task_id": e.task_id, "status": e.status, "question": e.question,
            "cost": e.cost, "attempts": e.attempts, "parked_at": e.parked_at,
            "last_activity": e.last_activity}


def _plans_roots() -> dict[str, Path]:
    """Every app the Plans page may read: registered apps plus read-only ones."""
    out: dict[str, Path] = {}
    reg = _registry()
    for name in reg.names():
        try:
            out[name] = Path(reg.path(name))
        except ValueError:
            continue
    pseudo = (PLANS_PSEUDO_APPS if PLANS_PSEUDO_APPS is not None
              else plans._pseudo_apps())
    for name, root in pseudo.items():
        root = Path(root)
        if root.is_dir():
            out[name] = root
    return out


def _plans_scan() -> dict[str, list]:
    reg = _registry()
    pseudo = (PLANS_PSEUDO_APPS if PLANS_PSEUDO_APPS is not None
              else plans._pseudo_apps())
    return plans.scan_all_cached(reg, pseudo)


def _plan_links(repo: str) -> tuple[dict, dict]:
    """Queue rows by finding id and proposals by the plan item they promote.

    One join keeps the Plans page honest: a plan task already done or rejected
    in the queue is not offered again, and a handover leftover that has become
    a proposal says so in place.
    """
    try:
        tasks = load_queue(repo)
    except (OSError, ValueError):
        tasks = []
    by_finding = {}
    by_id = {}
    for t in tasks:
        by_finding[t.finding_id] = t
        by_id[t.id] = t
    try:
        props = proposals.load(repo)
    except (OSError, ValueError):
        props = []
    by_reason = {}
    for p in props:
        if p.promote_reason:
            by_reason[p.promote_reason] = p
    return {"tasks": by_finding, "tasks_by_id": by_id,
            "proposals": by_reason}


PLAN_DETAIL_LIMIT = 2500


def _plan_item_dict(i, links: dict | None = None) -> dict:
    task = None
    prop = None
    if links:
        task = links["tasks"].get(i.id)
        prop = links["proposals"].get(i.id)
        if task is None and prop is not None and prop.task_id:
            task = links["tasks_by_id"].get(prop.task_id)
    detail = i.detail
    if len(detail) > PLAN_DETAIL_LIMIT:
        detail = (detail[:PLAN_DETAIL_LIMIT]
                  + "\n… open the source for the rest")
    return {"id": i.id, "repo": i.repo, "kind": i.kind,
            "source_path": i.source_path, "line_no": i.line_no,
            "title": i.title, "detail": detail, "done": i.done,
            "dispatchable": i.dispatchable, "triageable": i.triageable,
            "task_id": task.id if task is not None else "",
            "task_status": task.status if task is not None else "",
            "proposal_id": prop.id if prop is not None else "",
            "proposal_status": prop.status if prop is not None else ""}


def _task_last_error(repo: str, task_id: str) -> str:
    """Why the task's latest recorded step stopped, for the Queue row.

    The note of the newest batch entry for this task, when that entry is
    `failed`; empty otherwise. A newer running/done entry means an earlier
    refusal is history, not the task's state -- so a row shows a reason only
    while it is the latest word. Refused starts leave exactly this evidence
    behind, and before this the Queue showed none of it.
    """
    newest = None                # ((started, id), entry)
    for bid in batch_mod.list_batches():
        try:
            b = batch_mod.load(bid)
        except ValueError:
            continue
        if b.repo != repo:
            continue
        key = (b.started or "", b.id or "")
        for e in b.entries:
            if e.task_id != task_id:
                continue
            if newest is None or key > newest[0]:
                newest = (key, e)
    if newest is None or newest[1].status != "failed":
        return ""
    return newest[1].note or ""


def _queue_rows(repo: str) -> list[dict]:
    """`queue_rows` plus the why: one reason per row, from the batches."""
    rows = queue_rows(repo)
    for row in rows:
        row["last_error"] = _task_last_error(repo, row["id"])
    return rows








































def _autopilot_payload() -> dict:
    reg = _registry()
    cfg = autopilot.load_config()
    free_gb = autopilot.disk_free_gb()
    c = safe_client()
    uses_go = autopilot.uses_opencode_go(reg)
    qev = quota.current_evaluation(c, user_reserve_pct=cfg.user_reserve_pct)
    mode, reason = autopilot.shift_mode(cfg, reg, free_gb=free_gb, quota_eval=qev, client=c)
    allowed = mode in ("full", "free_only")
    eff = model_pool.effective_free_pool(reg)
    return {
        "config": dataclasses.asdict(cfg),
        "allowed": allowed,
        "shift_mode": mode,
        "reason": reason,
        "quota": qev.to_dict(),
        "uses_opencode_go": uses_go,
        "disk_free_gb": free_gb,
        "pricing": pricing.block(),
        "free_pool_mode": reg.free_pool_mode,
        "free_pool_exclude": list(reg.free_pool_exclude),
        "free_pool_status": model_pool.pool_status(eff),
        "state": autopilot.load_state(),
    }




















def serve(host: str = "127.0.0.1", port: int = 8766,
          probe_serial: str = "") -> None:
    global _PROBE_SERIAL
    _PROBE_SERIAL = probe_serial
    repaired = startup_landings()
    if repaired:
        print(f"foreman: repaired {repaired} interrupted landing(s)")
    repaired_aa = startup_auto_answers()
    if repaired_aa:
        print(f"foreman: escalated {repaired_aa} interrupted auto-answer(s)")
    repaired_installs = startup_installs()
    if repaired_installs:
        print(f"foreman: repaired {repaired_installs} interrupted "
              f"install job(s)")
    repaired_cr = startup_critique_reviews()
    if repaired_cr:
        print(f"foreman: reconciled {repaired_cr} interrupted critique review(s)")
    if not ensure_service():
        print("foreman: OpenCode service unavailable — runs are paused")
    c = safe_client()
    touched = startup_reconcile(c)
    if touched:
        if c is None:
            print(f"foreman: failed {touched} stranded run(s) after a restart")
        else:
            print(f"foreman: re-attached {touched} batch(es) to live sessions")
    threading.Thread(target=_poll_loop, daemon=True).start()
    threading.Thread(target=_prove_loop, daemon=True).start()
    httpd = ThreadingHTTPServer((host, port), ForemanRequestHandler)
    print(f"foreman on http://{host}:{port}")
    httpd.serve_forever()


orchestrator.bind_host(sys.modules[__name__])