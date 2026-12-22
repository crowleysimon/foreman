"""Thin HTTP adapter over bundle/diff/decisions/review.

No business logic lives here. Localhost and same-origin only, following the
rule superpowers-kanban already applies to its own server.
"""
from __future__ import annotations

import dataclasses
import json
import mimetypes
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer as _StdThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import sweepbridge  # noqa: F401  first: it is what puts sweep on sys.path
import appstate
import auto_answer
import autopilot
import batch as batch_mod
import budget
import critique
import fieldnotes
import install
import landing
import model_pool
import orchestrator
import plans
import pricing
import probe
import proposals
import quota
import registry
import repair
import routes_autopilot
import routes_landings
import routes_proposals
import routes_runs
import store
import summaries
from appcontext import AppContext, safe_child_path
from bundle import RunBundle, read_bundle, read_bundle_meta
from device import DeviceError, Refusal as DeviceRefusal
from fixqueue import provenance_source, queue_rows
from runner import GIT_TIMEOUT_S, Refusal
from sweepbridge import load_queue

STATIC = Path(__file__).resolve().parent / "static"
_SAFE = re.compile(r"^[A-Za-z0-9._-]+$")
_LOCAL_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})
_CSP = (
    "default-src 'self'; img-src 'self' data:; "
    "style-src 'self' 'unsafe-inline'; script-src 'self'"
)

# Tests replace this with an explicit map (often `{}`) so a Plans route test
# never walks the real foreman/family trees. `None` means the production
# default from plans._pseudo_apps().
PLANS_PSEUDO_APPS: dict[str, Path] | None = None
PLAN_DETAIL_LIMIT = 2500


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
            port_str = rest[1:]
            if not rest.startswith(":") or not port_str.isascii() or not port_str.isdigit():
                return None
            port = int(port_str)
            if not (1 <= port <= 65535):
                return None
        else:
            port = None
        return inner.lower(), port
    if ":" in host:
        hostname, port_str = host.rsplit(":", 1)
        if not port_str.isascii() or not port_str.isdigit():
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


def _registry():
    return registry.load()


def _runs_dir() -> Path:
    """The run-bundle store the Review screen reads. Read at call time."""
    return appstate.RUNS_DIR


def _run_ids() -> list[str]:
    return DEFAULT_CONTEXT.bundle_index.run_ids(_runs_dir())


def _now() -> str:
    return store.utc_stamp()


def app_root(repo: str) -> Path:
    """Where the app named `repo` lives, per the registry."""
    return _registry().path(repo)


def client():
    from opencode_client import Client, discover
    return Client(discover())


def safe_client():
    """The client, or None when discovery cannot produce one at all."""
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
    """One start attempt, then a re-check. Never leaves the user guessing."""
    import opencode_client
    down = (opencode_client.ServiceUnavailable, opencode_client.ServiceError,
            OSError, ValueError)
    try:
        client().info()
        return True
    except down:
        try:
            subprocess.run(["opencode", "service", "start"],
                           capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            client().info()
            return True
        except down:
            return False


def device_for(repo: str, serial: str = ""):
    """The device an app's serial resolves to. Tests' injection point."""
    from device import connect
    return connect(appstate.ADB_DEFAULT,
                   serial or probe.serial_for(repo, _registry()))


def probe_preflight(repo: str, path: Path, pkg: str, serial: str = ""):
    """Build + install the debug copy before a probe starts. Injection point."""
    return install.preflight(path, pkg, device_for(repo, serial), prove_run)


def ensure_probe_emulator(serial: str = "") -> None:
    """Ensure the TT9 emulator is booted and agent-ready. Injection point."""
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


def _model_catalog(models: list[dict]) -> list[dict]:
    """Active, tool-capable models grouped by provider for the picker."""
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


def _bundles(ctx: AppContext | None = None) -> list[tuple[str, RunBundle]]:
    """Every readable run bundle in run-id order via the locked bundle cache."""
    c = ctx or DEFAULT_CONTEXT
    return c.bundle_index.all_bundles(c.runs_dir(), reader=read_bundle)


def _latest_bundle(repo: str, ctx: AppContext | None = None):
    """Newest valid bundle for an app, by (started, run id); None when none."""
    c = ctx or DEFAULT_CONTEXT
    return c.bundle_index.latest_bundle(
        repo, c.runs_dir(), reader=read_bundle, meta_reader=read_bundle_meta,
    )


def _latest_bundles(ctx: AppContext | None = None) -> dict[str, tuple[str, RunBundle]]:
    """Newest valid bundle per app in one metadata scan."""
    c = ctx or DEFAULT_CONTEXT
    return c.bundle_index.latest_bundles(
        c.runs_dir(), reader=read_bundle, meta_reader=read_bundle_meta,
    )


def _previous_bundle(rid: str, ctx: AppContext | None = None):
    """Previous bundle of the same app via metadata-only scan."""
    c = ctx or DEFAULT_CONTEXT
    return c.bundle_index.previous_bundle(
        rid, c.runs_dir(), reader=read_bundle, meta_reader=read_bundle_meta,
    )


_default_latest_bundle = _latest_bundle


def _ctx_latest_bundle(repo: str):
    return _latest_bundle(repo)


def _ctx_latest_bundles():
    return _latest_bundles() if _latest_bundle is _default_latest_bundle else None


_ctx_latest_bundle.all_bundles = _ctx_latest_bundles


# Default shared context and orchestrator for the HTTP server.
DEFAULT_CONTEXT = AppContext(
    registry_fn=lambda: _registry(),
    client_fn=lambda: client(),
    safe_client_fn=lambda: safe_client(),
    prove_run_fn=lambda cmd, path: prove_run(cmd, path),
    latest_bundle_fn=_ctx_latest_bundle,
    now_fn=lambda: _now(),
    app_root_fn=lambda repo: app_root(repo),
    runs_dir_fn=lambda: _runs_dir(),
    probe_preflight_fn=lambda repo, path, pkg, serial="": probe_preflight(repo, path, pkg, serial),
    ensure_service_fn=lambda: ensure_service(),
    web_url_fn=lambda: web_url(),
    service_up_fn=lambda: _service_up(),
    device_for_fn=lambda repo, serial="": (
        device_for(repo, serial) if serial else device_for(repo)
    ),
    ensure_probe_emulator_fn=lambda serial="": ensure_probe_emulator(serial),
    read_bundle_fn=lambda path: read_bundle(path),
    read_bundle_meta_fn=lambda path: read_bundle_meta(path),
)
DEFAULT_ORCHESTRATOR = orchestrator.Orchestrator(DEFAULT_CONTEXT)


# Public lifecycle entrypoints delegating to DEFAULT_ORCHESTRATOR.
def tick() -> int:
    return DEFAULT_ORCHESTRATOR.tick()


def startup_landings() -> int:
    return DEFAULT_ORCHESTRATOR.startup_landings()


def startup_auto_answers() -> int:
    return DEFAULT_ORCHESTRATOR.startup_auto_answers()


def startup_installs() -> int:
    return DEFAULT_ORCHESTRATOR.startup_installs()


def startup_critique_reviews() -> int:
    return DEFAULT_ORCHESTRATOR.startup_critique_reviews()


def startup_budgets() -> int:
    return DEFAULT_ORCHESTRATOR.startup_budgets()


def startup_factory_runs() -> int:
    return DEFAULT_ORCHESTRATOR.startup_factory_runs()


def startup_worktrees() -> int:
    return DEFAULT_ORCHESTRATOR.startup_worktrees()


def startup_reconcile(c, *, prune: bool = True) -> int:
    return DEFAULT_ORCHESTRATOR.startup_reconcile(c, prune=prune)


_default_startup_reconcile = startup_reconcile


def startup_reconcile_all(c) -> dict[str, int]:
    batches = (
        startup_reconcile(c, prune=False)
        if startup_reconcile is _default_startup_reconcile
        else startup_reconcile(c)
    )
    return {
        "landings": startup_landings(),
        "auto_answers": startup_auto_answers(),
        "installs": startup_installs(),
        "critique_reviews": startup_critique_reviews(),
        "budgets": startup_budgets(),
        "factory_runs": startup_factory_runs(),
        "batches": batches,
        "worktrees": startup_worktrees(),
    }


def _proposals_payload(filter_name: str | None = None, ctx: AppContext | None = None) -> dict:
    """Every registered app's proposal cards and latest critique state."""
    c = ctx or DEFAULT_CONTEXT
    names = c.registry_fn().names()
    out = []
    for repo in names:
        tasks = {t.id: t.status for t in load_queue(repo)}
        for p in proposals.load(repo):
            card = dataclasses.asdict(p)
            card["value_score"] = proposals.value_score(p)
            card["task_status"] = tasks.get(p.task_id, "") if p.task_id else ""
            out.append(card)
    if filter_name == "high":
        out = [card for card in out if card.get("benefit_tier") == "high"]
    elif filter_name == "quick":
        out = [card for card in out if card.get("effort") == "S"
               and card.get("benefit_tier") in ("high", "medium")]
    elif filter_name == "parked":
        out = [card for card in out if card.get("status") == "parked-low-value"]
    prio = {"S1": 0, "S2": 1, "S3": 2}
    out.sort(key=lambda card: (-card.get("value_score", 0.0),
                               prio.get(card.get("priority", "S3"), 9),
                               card.get("created", "")))
    critiques = {}
    for cr in c.critiques_or_warn():
        critiques[cr.repo] = {"id": cr.id, "status": cr.status, "note": cr.note,
                              "question": cr.question}
    capture_repos = sorted({b.meta.app for _, b in _bundles(ctx=c) if b.meta.app})
    return {"proposals": out, "critiques": critiques, "repos": list(names),
            "capture_repos": capture_repos}


def _last_gate_for(repo: str, ctx: AppContext | None = None):
    """Newest recorded gate for a repo from the indexed batch cache."""
    return (ctx or DEFAULT_CONTEXT).batch_index.last_gate_for(repo)


def _annotations() -> dict:
    """Human annotations, or none when corrupt."""
    try:
        return summaries.notes()
    except ValueError:
        return {}


def _landing_is_current(record, commits) -> bool:
    """Whether a landing verdict belongs to work still on the branch."""
    current = {str(c.get("sha", "")) for c in (commits or ())
               if isinstance(c, dict)}
    current.discard("")
    recorded = {str(c.get("sha", "")) for c in (record.commits or ())
                if isinstance(c, dict)}
    if record.work_tip:
        recorded.add(str(record.work_tip))
    recorded.discard("")
    return bool(current & recorded)


def _pending_payload(ctx: AppContext | None = None, orch: orchestrator.Orchestrator | None = None) -> dict:
    """The To-land panel's per-repo view using indexed batch state."""
    c = ctx or DEFAULT_CONTEXT
    o = orch or DEFAULT_ORCHESTRATOR
    known = _annotations()
    reg = c.registry_fn()
    repos = []
    for repo in reg.names():
        path = c.app_root(repo)
        status = landing.status_for(path)
        discarded = landing.reverted_shas(repo)
        hidden = discarded | landing.reverted_revert_shas(repo)
        commits = [cm for cm in status["commits"] if cm["sha"] not in hidden]
        latest = landing.latest_for(repo)
        last_repair = repair.latest_for(repo)
        last_gate = _last_gate_for(repo, ctx=c)
        stale_landing = bool(
            latest is not None
            and latest.status in ("held", "failed", "exhausted", "infra_failed")
            and not _landing_is_current(latest, commits))
        if (latest is not None and not stale_landing
                and latest.status in ("failed", "exhausted") and latest.gate):
            last_gate = {"passed": latest.gate.get("passed"),
                         "reason": latest.gate.get("reason", "")}
        busy_reason = o.action_busy_reason(repo, include_install=False)
        repos.append({
            "repo": repo,
            "base": status["base"],
            "commits": commits,
            "reverted": sum(1 for cm in status["commits"] if cm["sha"] in discarded),
            "dirty": status["dirty"],
            "note": status["note"],
            "busy": busy_reason is not None,
            "busy_reason": busy_reason or "",
            "auto_land": reg.auto_land_for(repo),
            "landing": None if latest is None or stale_landing else {
                "id": latest.id, "status": latest.status,
                "note": latest.note, "post": latest.post,
                "mode": latest.mode, "tier": latest.tier,
                "bundle": latest.bundle, "work_tip": latest.work_tip},
            "repair": None if last_repair is None else {
                "id": last_repair.id, "status": last_repair.status,
                "note": last_repair.note},
            "repairable": (latest is not None and not stale_landing
                           and repair.repairable(latest)),
            "last_gate": last_gate,
            "tainted": any(f"{repo}:{cm['sha']}" in known for cm in commits),
        })
    return {"repos": repos}


def _unlanded_count(ctx: AppContext | None = None, orch: orchestrator.Orchestrator | None = None) -> int:
    c = ctx or DEFAULT_CONTEXT
    o = orch or DEFAULT_ORCHESTRATOR

    def _compute() -> int:
        return sum(len(r.get("commits") or []) for r in _pending_payload(ctx=c, orch=o).get("repos", []))

    return c.cached_pending_count(_compute, ttl=10.0)


def _landing_attention_items(ctx: AppContext | None = None) -> list[landing.Landing]:
    """Held, exhausted, or infra_failed landings with active pending commits."""
    c = ctx or DEFAULT_CONTEXT
    out: list[landing.Landing] = []
    for repo in c.registry_fn().names():
        latest = landing.latest_for(repo)
        if latest is None or latest.status not in ("held", "exhausted", "infra_failed"):
            continue
        try:
            root = c.app_root(repo)
            if not landing._has_branch(root, landing.WORK_BRANCH):
                continue
            active = landing.active_pending_commits(repo, root)
            if not active or not _landing_is_current(latest, active):
                continue
        except (Refusal, OSError, ValueError):
            continue
        out.append(latest)
    return out


def _is_auto_answering(session_id: str, question: dict | None, ctx: AppContext | None = None) -> bool:
    """True while a parked `question` form is actively being resolved."""
    if not session_id or not isinstance(question, dict):
        return False
    if question.get("kind") != "question":
        return False
    c = ctx or DEFAULT_CONTEXT
    with c.auto_answer_lock:
        if any(sid == session_id for sid, _fid in c.auto_answer_active):
            return True
    return auto_answer.has_resolving_for_session(session_id)


def _needs_you(ctx: AppContext | None = None) -> list[dict]:
    """Everything parked waiting on the operator."""
    c = ctx or DEFAULT_CONTEXT
    out = []
    for b in c.batch_index.all_batches():
        for e in b.entries:
            if e.status == "parked":
                if _is_auto_answering(e.session_id, e.question, ctx=c):
                    continue
                out.append({"kind": "batch", "app": b.repo, "id": b.id,
                            "task": e.task_id,
                            "title": (e.question or {}).get("title", "")})
    for cr in c.critiques_or_warn():
        if cr.status == "parked":
            out.append({"kind": "critique", "app": cr.repo, "id": cr.id,
                        "task": "", "title": (cr.question or {}).get("title", "")})
    for p in c.probes_or_warn():
        if p.status == "parked":
            out.append({"kind": "probe", "app": p.app, "id": p.id,
                        "task": "", "title": (p.question or {}).get("title", "")})
    for r in c.repairs_or_warn():
        if r.status == "parked":
            if _is_auto_answering(r.session_id, r.question, ctx=c):
                continue
            out.append({"kind": "repair", "app": r.repo, "id": r.id,
                        "task": "", "title": (r.question or {}).get("title", "")})
    for l in _landing_attention_items(ctx=c):
        out.append({"kind": "landing", "app": l.repo, "id": l.id,
                    "task": l.status, "title": l.note or l.status})
    return out


def _device_connected(ctx: AppContext | None = None) -> bool:
    """Does adb answer for the first registered app's serial? Cached ~5 s."""
    c = ctx or DEFAULT_CONTEXT
    dev_fn = c.device_for_fn or device_for

    def _compute() -> bool:
        try:
            names = c.registry_fn().names()
            if names:
                dev_fn(names[0])
                return True
        except Exception:                                  # noqa: BLE001
            return False
        return False

    return c.cached_device_connected(_compute, ttl=5.0)


def _device_block(ctx: AppContext | None = None) -> dict:
    """The overview's device block: the rail button's whole state."""
    c = ctx or DEFAULT_CONTEXT
    try:
        job = install.latest()
    except (OSError, ValueError):
        job = None
    probe_app = ""
    for p in c.probes_or_warn():
        if p.status in ("running", "parked"):
            probe_app = p.app
            break
    block = {"connected": False, "probe": probe_app, "job": None, "note": ""}
    try:
        block["connected"] = _device_connected(ctx=c)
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


def _overview_payload(ctx: AppContext | None = None, orch: orchestrator.Orchestrator | None = None) -> dict:
    """The rail's cheap poll: service health, web URL, counts, parked work."""
    c = ctx or DEFAULT_CONTEXT
    o = orch or DEFAULT_ORCHESTRATOR
    reg = c.registry_fn()
    names = reg.names()
    tasks = [t for name in names for t in load_queue(name)]
    pending = [t for t in tasks if t.status == "pending"]
    props = [p for name in names for p in proposals.load(name) if p.status == "open"]
    high_value = [p for p in props if p.benefit_tier == "high"]
    needs = _needs_you(ctx=c)
    try:
        plan_scan = plans.scan_all_cached(reg, {})
    except (OSError, ValueError):
        plan_scan = {}
    plans_open = sum(1 for rows in plan_scan.values() for i in rows if not i.done)
    try:
        budget_active = 1 if budget.is_running() else 0
    except (OSError, ValueError):
        budget_active = 0
    try:
        unsynced_notes = len(fieldnotes.partition_notes()[0])
    except (OSError, ValueError):
        unsynced_notes = 0
    landing_attn = sum(1 for n in needs if n.get("kind") == "landing")
    service_up = c.service_up_fn() if c.service_up_fn else _service_up()
    web = c.web_url_fn() if c.web_url_fn else web_url()
    return {
        "opencode": "up" if service_up else "down",
        "web": web,
        "pricing": pricing.block(),
        "counts": {
            "queue_pending": len(pending),
            "runs_active": len(o.live_batch_repos()),
            "runs_queued": len(o.queued_batch_repos()),
            "landings_active": len(c.landing | c.autoland_waiting),
            "probes_active": o.probes_active(),
            "critiques_active": o.critique_count(),
            "repairs_active": o.repair_count(),
            "needs_you": len(needs),
            "unlanded_commits": _unlanded_count(ctx=c, orch=o),
            "landing_attention": landing_attn,
            "field_notes_unsynced": unsynced_notes,
            "proposals_pending": len(props),
            "plans_open": plans_open,
            "budget_active": budget_active,
            "proposals_high_value": len(high_value),
        },
        "device": _device_block(ctx=c),
        "needs_you": needs,
    }


def _repo_diff_text(repo: str, ctx: AppContext | None = None) -> str | None:
    """The repo's work-branch diff text, or None when there is no base branch."""
    p = (ctx or DEFAULT_CONTEXT).app_root(repo)
    try:
        base = landing.base_branch(p)
    except Refusal:
        return None
    out = subprocess.run(
        ["git", "-C", str(p), "-c", "color.ui=false",
         "-c", "format.pretty=medium",
         "log", "--stat", "--patch",
         f"{base}..{landing.WORK_BRANCH}"],
        capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
    return out.stdout or out.stderr or "(nothing to land)"


def _has_commits(diff_text: str | None) -> bool:
    """True when the text is a real `git log` body."""
    return bool(diff_text) and diff_text.startswith("commit ")


def _summary_record(repo: str, ctx: AppContext | None = None):
    """Newest summary for the repo's current diff, or None."""
    text = _repo_diff_text(repo, ctx=ctx)
    if not _has_commits(text):
        return None, text
    sha = summaries.diff_sha(text)
    s = summaries.load(summaries.key_for(repo, sha))
    return (summaries.freshen(s) if s else None), text


def _summary_facts(repo: str, commits: list[dict], ctx: AppContext | None = None):
    """Prompt facts for summary generation using indexed batch proof commits."""
    c = ctx or DEFAULT_CONTEXT
    shas = [cm["sha"] for cm in commits]
    subjects = [cm["subject"] for cm in commits]
    matched = c.batch_index.summary_matches_for(repo)
    tasks = {t.id: t for t in load_queue(repo)}
    lines: list[str] = []
    seen: set[str] = set()
    gate = None
    source = ""
    for sha in shas:
        hit = next(
            ((task_id, batch_gate) for commit, task_id, batch_gate in matched
             if commit == sha or commit.startswith(sha) or sha.startswith(commit)),
            None,
        )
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


def _summary_bg(
    repo, diff_text, shas, subjects, tasks, provenance,
    ctx: AppContext | None = None, orch: orchestrator.Orchestrator | None = None,
) -> None:
    """Background summary generation via OpenCode with free-pool failover."""
    c_ctx = ctx or DEFAULT_CONTEXT
    o = orch or DEFAULT_ORCHESTRATOR
    reg = c_ctx.registry_fn()
    c = c_ctx.safe_client_fn()
    allow_paid = o.paid_quota_allowed(reg, c)
    chosen_ref, chosen_tier = model_pool.resolve_for_role(
        reg, "summary", allow_paid_fallback=allow_paid,
    )
    if chosen_ref is None:
        summaries.save(summaries.Summary(
            repo=repo, shas=tuple(shas or ()),
            diff_sha256=summaries.diff_sha(diff_text),
            status="failed", text=None, provenance=provenance or {},
            meta={}, error="no free model available while OpenCode Go quota is paused",
            started_at=c_ctx.now_fn(),
        ))
        return
    model_label = registry.format_model(chosen_ref) or "executor"

    def _transport(sys_p, usr_p, _m, _k):
        tried: set[str] = set()
        ref = chosen_ref
        tier = chosen_tier
        failovers = 0
        cli = c or c_ctx.client_fn()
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
        transport=_transport, key="", model=model_label,
    )


def _land_bg(
    record, ctx: AppContext | None = None, orch: orchestrator.Orchestrator | None = None
) -> None:
    """Background landing; always closes stranded running records and frees claim."""
    c = ctx or DEFAULT_CONTEXT
    o = orch or DEFAULT_ORCHESTRATOR
    try:
        root = c.app_root(record.repo)
        commits_for_dec = list(record.commits or ())
        lineage = record.lineage_id
        if not lineage:
            try:
                active_for_dec = landing.active_pending_commits(record.repo, root)
                lineage = landing.lineage_for(active_for_dec or commits_for_dec)
            except (Refusal, OSError):
                lineage = landing.lineage_for(commits_for_dec)
        decs = o.decisions_for_commits(record.repo, commits_for_dec, lineage)
        out = landing.land(record.repo, root, c.prove_run_fn,
                           record=record, decisions=decs)
        o.maybe_propagate_landing(out, commits_for_dec)
    except Exception as exc:                              # noqa: BLE001
        try:
            current = landing.load(record.id)
        except ValueError:
            current = None
        if current is not None and current.status == "running":
            landing.finish(current, "failed", f"{type(exc).__name__}: {exc}")
    finally:
        with c.dispatch_lock:
            c.landing.discard(record.repo)


def _done_working_bg(
    job, apps, ctx: AppContext | None = None, orch: orchestrator.Orchestrator | None = None
) -> None:
    """Background install job; releases device claim on every path."""
    c = ctx or DEFAULT_CONTEXT
    o = orch or DEFAULT_ORCHESTRATOR
    dev_fn = c.device_for_fn or device_for
    try:
        install.done_working(job, apps, dev_fn, c.prove_run_fn, o.repo_busy_reason)
    except Exception as exc:                              # noqa: BLE001
        try:
            current = install.load(job.id)
        except (OSError, ValueError):
            current = job
        install.finish(current, "failed", f"{type(exc).__name__}: {exc}")
    finally:
        with c.device_lock:
            c.install_job["id"] = ""


def _proposal_store_repo(proposal_id: str) -> str:
    """The repo an id names: ids are `repo:proposal:<digest>`."""
    repo, sep, rest = proposal_id.partition(":proposal:")
    return repo if sep and rest else ""


def _dispatch_all(
    reg, ctx: AppContext | None = None, orch: orchestrator.Orchestrator | None = None
) -> dict:
    """Create one batch per app with pending work; the tick owns starting."""
    c = ctx or DEFAULT_CONTEXT
    o = orch or DEFAULT_ORCHESTRATOR
    created: list[dict] = []
    skipped: list[dict] = []
    with c.dispatch_lock:
        for repo in reg.names():
            try:
                if repo in o.busy_repos():
                    skipped.append({"repo": repo, "why": "a batch is already active"})
                    continue
                pending = [t.id for t in load_queue(repo) if t.status == "pending"]
                if not pending:
                    skipped.append({"repo": repo, "why": "nothing to dispatch"})
                    continue
                b = batch_mod.new_batch(repo, pending, c.now_fn(), origin="manual")
                batch_mod.save(b)
            except (OSError, ValueError) as exc:
                skipped.append({"repo": repo, "why": f"dispatch failed: {exc}"})
                continue
            created.append({"repo": repo, "batch": b.id, "tasks": len(pending)})
    return {"batches": created, "skipped": skipped}


def _transcript(messages: list[dict]) -> list[dict]:
    """Flatten chronological messages into reader rows, oldest first (last 60)."""
    rows: list[dict] = []
    for m in messages:
        kind = m.get("type")
        if kind == "user":
            rows.append({"role": "you", "text": str(m.get("text", "")), "tools": []})
        elif kind == "assistant":
            parts = m.get("content") or []
            text = "\n".join(str(p.get("text", "")) for p in parts
                             if p.get("type") == "text" and p.get("text"))
            tools = [str(p.get("name", "")) for p in parts if p.get("type") == "tool"]
            rows.append({"role": "agent", "text": text, "tools": tools})
        elif kind == "idle":
            rows.append({"role": "idle", "text": str(m.get("outcome", "")), "tools": []})
    return rows[-60:]


def _live_entry(bid: str, task_id: str):
    """The entry a live/answer request names, or a named refusal."""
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
    try:
        c = critique.load(cid)
    except ValueError:
        return None, (404, b"no such critique")
    if not c.session_id:
        return None, (404, b"no session for this critique")
    return c, None


def _probe_for_live(pid: str):
    try:
        p = probe.load(pid)
    except ValueError:
        return None, (404, b"no such probe")
    if not p.session_id:
        return None, (404, b"no session for this probe")
    return p, None


def _repair_for_live(rid: str):
    try:
        r = repair.load(rid)
    except ValueError:
        return None, (404, b"no such repair")
    if not r.session_id:
        return None, (404, b"no session for this repair")
    return r, None


def _session_alive(cli, session_id: str) -> bool:
    import opencode_client
    try:
        return cli.session(session_id) is not None
    except (opencode_client.ServiceUnavailable, opencode_client.ServiceError,
            OSError, ValueError):
        return True


def _live_payload(session_id: str, status: str, ctx: AppContext | None = None):
    """Transcript and waiting controls for one live GET."""
    import opencode_client
    ctx = ctx or DEFAULT_CONTEXT
    try:
        c = ctx.client_fn()
        forms = c.forms(session_id)
        perms = c.permissions(session_id)
        messages = c.messages(session_id)
        session = c.session(session_id) or {}
    except opencode_client.ServiceUnavailable as exc:
        return None, (503, f"OpenCode service unavailable: {exc}".encode("utf-8"))
    except opencode_client.ServiceError as exc:
        if exc.status == 404:
            if not _session_alive(c, session_id):
                return None, (404, b"session is gone")
            return None, (503, b"park state unavailable; refresh")
        return None, (
            502,
            f"OpenCode service {exc.status}: {exc.body[:300]}".encode("utf-8"))
    except (OSError, ValueError) as exc:
        return None, (503, f"OpenCode service unavailable: {exc}".encode("utf-8"))
    if forms:
        first = forms[0]
        fid = str(first.get("id", ""))
        waiting = {"kind": "question", "form_id": fid,
                   "title": str(first.get("title", "")),
                   "fields": first.get("fields") or []}
        aa = auto_answer.find_for_form(session_id, fid)
        if aa is not None and aa.status in ("escalated", "failed"):
            waiting["auto_answer"] = {
                "id": aa.id, "status": aa.status,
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
                   "resources": [str(r) for r in (first.get("resources") or [])]}
    else:
        waiting = None
    return {"session_id": session_id, "status": status,
            "messages": _transcript(messages),
            "cost": session.get("cost", 0),
            "waiting": waiting}, None


def _answer_payload(session_id: str, payload: dict, ctx: AppContext | None = None):
    """Reply to whatever form or permission is waiting on `session_id`."""
    import opencode_client
    ctx = ctx or DEFAULT_CONTEXT
    try:
        c = ctx.client_fn()
        forms = c.forms(session_id)
        if forms:
            answer = payload.get("answer")
            if not isinstance(answer, dict) or not answer:
                return None, (400, b"answer must be a non-empty object")
            form = forms[0]
            if str(payload.get("form_id", "")) != str(form.get("id", "")):
                return None, (409, b"the question changed; refresh")
            c.reply_form(session_id, str(form.get("id", "")), answer)
            return {"ok": True}, None
        perms = c.permissions(session_id)
        if perms:
            decision = str(payload.get("decision", ""))
            if decision not in ("once", "always", "reject"):
                return None, (400, b"decision must be once, always or reject")
            request = perms[0]
            if str(payload.get("request_id", "")) != str(request.get("id", "")):
                return None, (409, b"the request changed; refresh")
            c.reply_permission(session_id, str(request.get("id", "")), decision)
            return {"ok": True}, None
    except opencode_client.ServiceUnavailable as exc:
        return None, (503, f"OpenCode service unavailable: {exc}".encode("utf-8"))
    except opencode_client.ServiceError as exc:
        if exc.status == 404:
            if not _session_alive(c, session_id):
                return None, (404, b"session is gone")
            return None, (409, b"park state unavailable; refresh")
        return None, (409, exc.body.encode("utf-8"))
    except (OSError, ValueError) as exc:
        return None, (503, f"OpenCode service unavailable: {exc}".encode("utf-8"))
    return None, (409, b"nothing is waiting")


def _next_question(session_id: str, ctx: AppContext | None = None):
    """Best-effort park snapshot after an answer, or None."""
    import opencode_client
    from dispatch import park_snapshot
    ctx = ctx or DEFAULT_CONTEXT
    try:
        return park_snapshot(ctx.client_fn(), session_id)
    except (opencode_client.ServiceUnavailable, opencode_client.ServiceError,
            OSError, ValueError):
        return None


def _entry_summary(e) -> dict:
    return {"task_id": e.task_id, "status": e.status, "question": e.question,
            "cost": e.cost, "attempts": e.attempts, "parked_at": e.parked_at,
            "last_activity": e.last_activity}


def _plans_pseudo_apps(ctx: AppContext | None = None) -> dict[str, Path]:
    if ctx is not None and ctx.plans_pseudo_apps is not None:
        return ctx.plans_pseudo_apps
    if PLANS_PSEUDO_APPS is not None:
        return PLANS_PSEUDO_APPS
    return plans._pseudo_apps()


def _plans_roots(ctx: AppContext | None = None) -> dict[str, Path]:
    c = ctx or DEFAULT_CONTEXT
    out: dict[str, Path] = {}
    reg = c.registry_fn()
    for name in reg.names():
        try:
            out[name] = Path(reg.path(name))
        except ValueError:
            continue
    for name, root in _plans_pseudo_apps(ctx).items():
        root = Path(root)
        if root.is_dir():
            out[name] = root
    return out


def _plans_scan(ctx: AppContext | None = None) -> dict[str, list]:
    c = ctx or DEFAULT_CONTEXT
    return plans.scan_all_cached(c.registry_fn(), _plans_pseudo_apps(ctx))


def _plan_links(repo: str) -> dict:
    try:
        tasks = load_queue(repo)
    except (OSError, ValueError):
        tasks = []
    by_finding = {t.finding_id: t for t in tasks}
    by_id = {t.id: t for t in tasks}
    try:
        props = proposals.load(repo)
    except (OSError, ValueError):
        props = []
    by_reason = {p.promote_reason: p for p in props if p.promote_reason}
    return {"tasks": by_finding, "tasks_by_id": by_id, "proposals": by_reason}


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
        detail = detail[:PLAN_DETAIL_LIMIT] + "\n… open the source for the rest"
    return {
        "id": i.id, "repo": i.repo, "kind": i.kind,
        "source_path": i.source_path, "line_no": i.line_no,
        "title": i.title, "detail": detail, "done": i.done,
        "dispatchable": i.dispatchable, "triageable": i.triageable,
        "task_id": task.id if task is not None else "",
        "task_status": task.status if task is not None else "",
        "proposal_id": prop.id if prop is not None else "",
        "proposal_status": prop.status if prop is not None else "",
    }


def _task_last_error(repo: str, task_id: str, ctx: AppContext | None = None) -> str:
    return (ctx or DEFAULT_CONTEXT).batch_index.task_last_error(repo, task_id)


def _queue_rows(repo: str, ctx: AppContext | None = None) -> list[dict]:
    c = ctx or DEFAULT_CONTEXT
    rows = queue_rows(repo)
    for row in rows:
        row["last_error"] = c.batch_index.task_last_error(repo, row["id"])
    return rows


def _autopilot_payload(ctx: AppContext | None = None) -> dict:
    c_ctx = ctx or DEFAULT_CONTEXT
    reg = c_ctx.registry_fn()
    cfg = autopilot.load_config()
    free_gb = autopilot.disk_free_gb()
    c = c_ctx.safe_client_fn()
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


class ForemanHTTPServer(_StdThreadingHTTPServer):
    """Threaded HTTP server carrying an explicit `AppContext` and `Orchestrator`."""

    def __init__(
        self,
        server_address,
        RequestHandlerClass,
        bind_and_activate: bool = True,
        *,
        ctx: AppContext | None = None,
        orch: orchestrator.Orchestrator | None = None,
    ):
        self.ctx = ctx if ctx is not None else DEFAULT_CONTEXT
        if orch is not None:
            self.orch = orch
        elif ctx is None:
            self.orch = DEFAULT_ORCHESTRATOR
        else:
            self.orch = orchestrator.Orchestrator(self.ctx)
        super().__init__(server_address, RequestHandlerClass, bind_and_activate)

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


# `serve()` looks this name up at call time (tests replace it with a fake server).
ThreadingHTTPServer = ForemanHTTPServer


class ForemanRequestHandler(BaseHTTPRequestHandler):
    server_version = "foreman/0.1"

    @property
    def ctx(self) -> AppContext:
        return getattr(self.server, "ctx", DEFAULT_CONTEXT)

    @property
    def orch(self) -> orchestrator.Orchestrator:
        return getattr(self.server, "orch", DEFAULT_ORCHESTRATOR)

    def log_message(self, fmt, *args):
        pass

    def _deny_foreign_origin(self) -> bool:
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
        """Parse POST body as a JSON object with strict ASCII Content-Length."""
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or not raw_len.strip():
            length = 0
        else:
            stripped = raw_len.strip()
            if not stripped.isascii() or not stripped.isdigit():
                return None, (400, b"unparseable body")
            length = int(stripped)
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

    def do_GET(self):  # noqa: N802
        if self._deny_foreign_origin():
            return
        path = urlparse(self.path).path

        if path == "/" or path == "/index.html":
            return self._file(STATIC / "index.html", "text/html")
        if path.startswith("/static/"):
            name = path[len("/static/"):]
            parts = name.split("/")
            if not name or not all(_SAFE.match(p) for p in parts):
                return self._send(400, b"bad path", "text/plain")
            target = safe_child_path(STATIC, *parts)
            if target is None:
                return self._send(400, b"bad path", "text/plain")
            return self._file(target, mimetypes.guess_type(name)[0] or "application/octet-stream")

        ctx = self.ctx
        for routes in (routes_autopilot, routes_proposals, routes_landings, routes_runs):
            if routes.handle_get(self, ctx, path):
                return
        self._send(404, b"not found", "text/plain")

    def do_POST(self):  # noqa: N802
        if self._deny_foreign_origin():
            return
        path = urlparse(self.path).path
        ctx = self.ctx
        for routes in (routes_autopilot, routes_proposals, routes_landings, routes_runs):
            if routes.handle_post(self, ctx, path):
                return
        self._send(404, b"not found", "text/plain")

    def _file(self, path: Path, ctype: str):
        if not path.is_file():
            return self._send(404, b"not found", "text/plain")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(path.stat().st_size))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(path.read_bytes())
        return True


def serve(host: str = "127.0.0.1", port: int = 8766,
          probe_serial: str = "") -> None:
    DEFAULT_CONTEXT.probe_serial = probe_serial
    if not ensure_service():
        print("foreman: OpenCode service unavailable — runs are paused")
    c = safe_client()
    counts = startup_reconcile_all(c)
    if counts["landings"]:
        print(f"foreman: repaired {counts['landings']} interrupted landing(s)")
    if counts["auto_answers"]:
        print(f"foreman: escalated {counts['auto_answers']} interrupted auto-answer(s)")
    if counts["installs"]:
        print(f"foreman: repaired {counts['installs']} interrupted install job(s)")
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
    threading.Thread(target=DEFAULT_ORCHESTRATOR.poll_loop, daemon=True).start()
    threading.Thread(target=DEFAULT_ORCHESTRATOR.prove_loop, daemon=True).start()
    httpd = ThreadingHTTPServer((host, port), ForemanRequestHandler)
    print(f"foreman on http://{host}:{port}")
    httpd.serve_forever()
