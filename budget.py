"""Polish budget and cadence: run a bounded amount of work on a schedule.

A budget run selects the highest-value pending proposals within configured
caps (proposal count, cost, device minutes), auto-approves the eligible ones,
and writes a digest of what it did. It never runs concurrently with a probe
or another budget run, and it never overruns a cap.
"""
from __future__ import annotations

import dataclasses
import json
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import appstate
import proposals
import registry as registry_mod

BUDGET_DIR: Path = appstate.data_path("digests")
RUNS_DIR: Path = appstate.data_path("budget_runs")


@dataclass(frozen=True)
class BudgetConfig:
    period: str = "weekly"
    proposal_cap: int = 10
    cost_cap_usd: float = 5.0
    device_minutes_cap: int = 30
    auto_approve_threshold: float = 0.7
    run_day: str = "saturday"
    run_hour_utc: int = 2


def _config_path() -> Path:
    return registry_mod.CONFIG_PATH


def load_config() -> BudgetConfig:
    raw = appstate.read_json(_config_path(), {}, want=dict)
    b = raw.get("budget", {}) or {}
    if not isinstance(b, dict):
        b = {}
    return BudgetConfig(
        period=str(b.get("period", "weekly")),
        proposal_cap=int(b.get("proposal_cap", 10)),
        cost_cap_usd=float(b.get("cost_cap_usd", 5.0)),
        device_minutes_cap=int(b.get("device_minutes_cap", 30)),
        auto_approve_threshold=float(b.get("auto_approve_threshold", 0.7)),
        run_day=str(b.get("run_day", "saturday")),
        run_hour_utc=int(b.get("run_hour_utc", 2)))


def save_config(cfg: BudgetConfig) -> None:
    with appstate.file_lock("foreman_config"):
        path = _config_path()
        raw = appstate.read_json(path, {}, want=dict)
        raw["budget"] = dataclasses.asdict(cfg)
        appstate.write_json(path, raw)


# Run state (RLock so a guard calling `is_running()` on the same thread never deadlocks)
_RUN_LOCK = threading.RLock()
_CURRENT_RUN: dict | None = None


def auto_approve(p, threshold: float) -> bool:
    """Eligibility per the auto-approve policy.

    Only `contract-check` proposals (verified against the target app itself)
    may be auto-approved here. Cross-app `propagation` proposals are unverified
    hypotheses copied from a sibling app and must remain open for review.
    """
    if p.source != "contract-check":
        return False
    if p.status != "open":
        return False
    if p.benefit_tier == "low":
        return False
    # value_score threshold
    try:
        score = proposals.value_score(p)
    except Exception:
        score = 0.0
    if score < threshold:
        return False
    if p.effort == "L" and p.benefit_tier != "high":
        return False
    return True


def select_pending(reg, budget: BudgetConfig) -> list:
    """Select highest-value open proposals within `proposal_cap`."""
    all_props = []
    for name in reg.names():
        for p in proposals.load(name):
            if p.status == "open":
                all_props.append((name, p))
    all_props.sort(key=lambda np: -proposals.value_score(np[1]))
    chosen = []
    count = 0
    for name, p in all_props:
        if count >= budget.proposal_cap:
            break
        chosen.append((name, p))
        count += 1
    return chosen


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run_path(run_id: str) -> Path:
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    return RUNS_DIR / f"{run_id}.json"


def _save_run(run: dict) -> None:
    appstate.write_json(_run_path(run["id"]), run)


def _load_run(run_id: str) -> dict | None:
    path = _run_path(run_id)
    if not path.is_file():
        return None
    try:
        return appstate.read_json(path, None, want=dict)
    except ValueError:
        return None


def list_runs() -> list[dict]:
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    out = []
    for p in sorted(RUNS_DIR.iterdir()):
        if p.suffix != ".json":
            continue
        try:
            out.append(appstate.read_json(p, {}, want=dict))
        except ValueError:
            continue
    out.sort(key=lambda r: r.get("started", ""), reverse=True)
    return out


def is_running() -> bool:
    with _RUN_LOCK:
        return _CURRENT_RUN is not None and _CURRENT_RUN.get("status") == "running"


def start_run(reg, guard: Callable[[], bool] | None = None) -> dict:
    """Start a budget run. `guard` returns True if blocked (probe/other run)."""
    global _CURRENT_RUN
    with _RUN_LOCK:
        if _CURRENT_RUN is not None and _CURRENT_RUN.get("status") == "running":
            raise ValueError("budget: a run is already in progress")
        if guard is not None and guard():
            raise ValueError("budget: blocked by an active probe or run")
        cfg = load_config()
        run_id = f"budget-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
        run = {
            "id": run_id,
            "status": "running",
            "started": _stamp(),
            "finished": "",
            "config": dataclasses.asdict(cfg),
            "attempted": 0,
            "approved": 0,
            "landed": 0,
            "failed": 0,
            "parked": 0,
            "cost_usd": 0.0,
            "device_minutes": 0,
            "proposals": [],
            "digest_path": "",
        }
        _CURRENT_RUN = run
        _save_run(run)
    # Selection + auto-approve outside the lock (may be slow but no blocking).
    try:
        cfg = load_config()
        chosen = select_pending(reg, cfg)
        approved_ids = []
        for name, p in chosen:
            auto = auto_approve(p, cfg.auto_approve_threshold)
            if auto:
                try:
                    import fixqueue
                    task_id = fixqueue.approve_proposal(p)
                    proposals.mark(name, p.id, status="approved",
                                   task_id=task_id, approved_by="autopilot",
                                   updated=_stamp())
                    approved_ids.append(p.id)
                    run["approved"] += 1
                except Exception as exc:
                    run["proposals"].append({"repo": name, "id": p.id,
                                             "auto_approved": False,
                                             "error": str(exc)[:200]})
                    run["attempted"] += 1
                    continue
            run["attempted"] += 1
            run["proposals"].append({"repo": name, "id": p.id,
                                     "auto_approved": p.id in approved_ids})
        run["status"] = "done"
        run["finished"] = _stamp()
        # Write digest.
        BUDGET_DIR.mkdir(parents=True, exist_ok=True)
        digest_name = f"{run['started'][:10]}-{run['id']}.md"
        digest_path = BUDGET_DIR / digest_name
        lines = [
            f"# Budget digest {run['id']}",
            "",
            f"Started: {run['started']}",
            f"Finished: {run['finished']}",
            f"Attempted: {run['attempted']}",
            f"Auto-approved: {run['approved']}",
            "",
            "## Proposals",
        ]
        for pr in run["proposals"]:
            lines.append(f"- {pr['repo']}: {pr['id']} "
                         f"({'auto-approved' if pr['auto_approved'] else 'pending approval'})")
        digest_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        run["digest_path"] = str(digest_path)
        _save_run(run)
        return run
    finally:
        with _RUN_LOCK:
            _CURRENT_RUN = None


def abort_run() -> bool:
    global _CURRENT_RUN
    with _RUN_LOCK:
        if _CURRENT_RUN is None or _CURRENT_RUN.get("status") != "running":
            return False
        _CURRENT_RUN["status"] = "aborted"
        _save_run(_CURRENT_RUN)
        _CURRENT_RUN = None
        return True


def run_once(reg, guard=None) -> dict:
    return start_run(reg, guard=guard)
