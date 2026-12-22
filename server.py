"""Thin HTTP adapter over bundle/diff/decisions/review.

No business logic lives here. Localhost and same-origin only, following the
rule superpowers-kanban already applies to its own server.
"""
from __future__ import annotations

import dataclasses
import json
import mimetypes
import os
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
from runner import GIT_TIMEOUT_S, Refusal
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
_CSP = (
    "default-src 'self'; img-src 'self' data:; "
    "style-src 'self' 'unsafe-inline'; script-src 'self'"
)


def safe_child_path(base_dir: Path, *parts: str) -> Path | None:
    """Resolve `base_dir / parts...` strictly inside `base_dir`, or None."""
    if not parts:
        return None
    for part in parts:
        if (not isinstance(part, str)
                or part in ("", ".", "..")
                or ".." in part
                or "\x00" in part
                or "/" in part
                or "\\" in part):
            return None
    try:
        base = base_dir.resolve()
        candidate = base.joinpath(*parts).resolve()
        if candidate == base or not candidate.is_relative_to(base):
            return None
    except (OSError, ValueError):
        return None
    return candidate

# Two dispatch POSTs can both pass the per-repo guard before either saves its
# record; this lock makes the check and the save one step. It is not held
# while a session starts -- starting is the poll tick's job.
# Tests replace this with an explicit map (often `{}`) so a Plans route test
# never walks the real foreman/family trees. `None` means the production
# default from plans._pseudo_apps().
import orchestrator
import routes_runs
import routes_proposals
import routes_landings
import routes_autopilot
from orchestrator import (
    MAX_AUTO_APPROVE_PER_TICK,
    _ACTIVE_PROBE_SERIALS,
    _AUTO_ANSWER_ACTIVE,
    _AUTO_ANSWER_LOCK,
    _AUTOLAND_WAITING,
    _CRITIQUE_REVIEW_ACTIVE,
    _CRITIQUE_REVIEW_LOCK,
    _CRITIQUE_STARTING,
    _DEVICE_LOCK,
    _DISPATCH_LOCK,
    _DISPATCH_STARTING,
    _HAND_PROVE_WAITING,
    _HUNT_STARTING,
    _INSTALL_JOB,
    _LANDING,
    _LIVE_ENTRY_STATES,
    _PROBE_LOCK,
    _PROPOSALS_LOCK,
    _PROVE_LOCK,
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
    startup_budgets,
    startup_critique_reviews,
    startup_factory_runs,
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


def _parse_host_port(host_header: str) -> tuple[str, int | None] | None:
    """Parse Host into (lowercase hostname, explicit port or None), or None if malformed."""
    host = host_header.strip()
    if not host:
        return "", None
    if host.startswith("["):
        inner, sep, rest = host[1:].partition("]")
        if not sep:
            return None
        if rest:
            if not rest.startswith(":") or not rest[1:].isdigit():
                return None
            port = int(rest[1:])
            if not (1 <= port <= 65535):
                return None
        else:
            port = None
        return inner.lower(), port
    if ":" in host:
        hostname, port_str = host.rsplit(":", 1)
        if not port_str.isdigit():
            return None
        port = int(port_str)
        if not (1 <= port <= 65535):
            return None
        return hostname.lower(), port
    return host.lower(), None


def _host_is_local(host_header: str) -> bool:
    """True when the Host header names localhost (with or without valid port)."""
    if not host_header.strip():
        return True  # absent Host is accepted (non-browser client)
    parsed = _parse_host_port(host_header)
    if parsed is None:
        return False
    hostname, _port = parsed
    return hostname in _LOCAL_HOSTNAMES


def _origin_is_local(origin_header: str, host_header: str = "") -> bool:
    """True when Origin is absent or a local http/https origin matching Host port."""
    if not origin_header:
        return True
    parsed = urlparse(origin_header)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False
    hostname = (parsed.hostname or "").lower()
    if hostname not in _LOCAL_HOSTNAMES:
        return False
    try:
        origin_port = parsed.port
    except ValueError:
        return False
    if origin_port is None:
        origin_port = 443 if scheme == "https" else 80
    if host_header.strip():
        host_parsed = _parse_host_port(host_header)
        if host_parsed is None:
            return False
        _host_name, host_port = host_parsed
        expected_port = host_port if host_port is not None else 80
        if origin_port != expected_port:
            return False
    return True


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


_BUNDLES_CACHE: dict = {"key": None, "value": ()}


def _run_store_signature(runs_dir: Path, rids: list[str]) -> tuple | None:
    """Cheap change fingerprint for the run store; None if unreadable."""
    parts = []
    try:
        for rid in rids:
            root = runs_dir / rid
            st = root.stat()
            parts.append((rid, "", st.st_ino, st.st_size,
                          st.st_mtime_ns, st.st_ctime_ns))
            stack = [(root, "")]
            while stack:
                directory, rel = stack.pop()
                with os.scandir(directory) as it:
                    entries = sorted(it, key=lambda entry: entry.name)
                subdirs = []
                for entry in entries:
                    child = f"{rel}/{entry.name}" if rel else entry.name
                    if entry.is_dir(follow_symlinks=False):
                        subdirs.append((entry.path, child))
                        continue
                    st = entry.stat(follow_symlinks=False)
                    parts.append((rid, child, st.st_ino, st.st_size,
                                  st.st_mtime_ns, st.st_ctime_ns))
                stack.extend(reversed(subdirs))
        return tuple(parts)
    except OSError:
        return None


def _bundles() -> list[tuple[str, RunBundle]]:
    """Every readable run bundle in run-id order.

    The one scan behind /api/runs and the Proposals capture flags. A bundle
    that is corrupt or physically unreadable -- bad JSON, a permission-denied
    or vanished artifact, an unreadable keys.ndjson -- is skipped, never
    fatal, the way critique.load_all and probe.load_all skip one bad record.

    Parsing every bundle is expensive and the Review/Proposals requests repeat
    it over mostly the same run store, so a single-entry cache keyed on the
    run list, each file's stat identity, and the active reader avoids it
    until an artifact is added, removed, or changed.
    """
    runs_dir = _runs_dir()
    rids = _run_ids()
    reader = read_bundle
    signature = _run_store_signature(runs_dir, rids)
    key = (None if signature is None else
           (str(runs_dir), tuple(rids), signature, id(reader)))
    if key is not None and _BUNDLES_CACHE.get("key") == key:
        return list(_BUNDLES_CACHE.get("value", ()))
    out = []
    for rid in rids:
        try:
            b = reader(runs_dir / rid)
        except (ValueError, OSError):
            continue
        out.append((rid, b))
    if key is not None:
        _BUNDLES_CACHE["key"] = key
        _BUNDLES_CACHE["value"] = tuple(out)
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
        capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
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
        """Reject non-local or cross-site requests. Ported from superpowers-kanban.

        Host header must be local for every request. Sec-Fetch-Site: cross-site
        is rejected. Origin header, when present, must parse to a local
        http/https origin whose port matches the Host header's port (default 80).
        Prefix-matching is not used: http://localhost.evil.example must be rejected.
        """
        host = self.headers.get("Host", "")
        if not _host_is_local(host):
            self._send(403, b"forbidden host", "text/plain")
            return True
        if self.headers.get("Sec-Fetch-Site", "").strip().lower() == "cross-site":
            self._send(403, b"forbidden origin", "text/plain")
            return True
        origin = self.headers.get("Origin", "")
        if origin and not _origin_is_local(origin, host):
            self._send(403, b"forbidden origin", "text/plain")
            return True
        return False

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", _CSP)

    def _send(self, status: int, body: bytes, ctype: str) -> bool:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)
        return True

    def _json(self, status: int, obj) -> bool:
        return self._send(status, (json.dumps(obj) + "\n").encode("utf-8"), "application/json")

    def _json_body(self, max_bytes: int = 1_048_576):
        """The POST body as a dict, or a named refusal.

        Validates non-negative Content-Length <= max_bytes (413 if exceeded),
        parses JSON, and requires a JSON object. Returns (payload, None) or
        (None, (status, body)).
        """
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or not raw_len.strip():
            length = 0
        else:
            try:
                length = int(raw_len.strip())
            except ValueError:
                return None, (400, b"unparseable body")
        if length < 0:
            return None, (400, b"unparseable body")
        if length > max_bytes:
            return None, (413, b"body too large")
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw:
            return {}, None
        try:
            payload = json.loads(raw)
        except ValueError:
            return None, (400, b"unparseable body")
        if not isinstance(payload, dict):
            return None, (400, b"unparseable body: must be a JSON object")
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
            if not name or not all(_SAFE.match(p) for p in parts):
                return self._send(400, b"bad path", "text/plain")
            target = safe_child_path(STATIC, *parts)
            if target is None:
                return self._send(400, b"bad path", "text/plain")
            return self._file(target, mimetypes.guess_type(name)[0] or "application/octet-stream")

        api = sys.modules[__name__]
        for routes in (routes_autopilot, routes_proposals, routes_landings,
                       routes_runs):
            if routes.handle_get(self, api, path):
                return
        self._send(404, b"not found", "text/plain")


    # ---- POST ------------------------------------------------------------
    def do_POST(self):  # noqa: N802
        if self._deny_foreign_origin():
            return
        path = urlparse(self.path).path
        api = sys.modules[__name__]
        for routes in (routes_autopilot, routes_proposals, routes_landings,
                       routes_runs):
            if routes.handle_post(self, api, path):
                return
        self._send(404, b"not found", "text/plain")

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
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(path.read_bytes())
        return True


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
    if not ensure_service():
        print("foreman: OpenCode service unavailable — runs are paused")
    c = safe_client()
    counts = startup_reconcile_all(c)
    if counts["landings"]:
        print(f"foreman: repaired {counts['landings']} interrupted landing(s)")
    if counts["auto_answers"]:
        print(f"foreman: escalated {counts['auto_answers']} interrupted auto-answer(s)")
    if counts["installs"]:
        print(f"foreman: repaired {counts['installs']} interrupted "
              f"install job(s)")
    if counts["critique_reviews"]:
        print(f"foreman: reconciled {counts['critique_reviews']} interrupted critique review(s)")
    if counts["budgets"]:
        print(f"foreman: failed {counts['budgets']} interrupted budget run(s)")
    if counts["factory_runs"]:
        print(f"foreman: failed {counts['factory_runs']} interrupted factory run(s)")
    touched = counts["batches"]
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