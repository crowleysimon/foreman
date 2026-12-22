"""Polish budget and cadence: run a bounded amount of work on a schedule.

A budget run selects the highest-value pending proposals within configured
caps (proposal count, cost, device minutes), auto-approves the eligible ones,
and writes a digest of what it did. It never runs concurrently with a probe
or another budget run, and it never overruns a cap.
"""
from __future__ import annotations

import dataclasses
import json
import os
import tempfile
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import appstate
import proposals
import registry as registry_mod
import usage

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


def _write_text_atomic(path: Path, text: str) -> None:
    """Write text atomically with fsync so readers never see partial files."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(path.parent), prefix=".tmp-", suffix=path.suffix or ".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _total_cost_usd() -> float:
    rep = usage.report(0)
    totals = rep.get("totals") if isinstance(rep, dict) else None
    if not isinstance(totals, dict):
        return 0.0
    return float(totals.get("cost_usd") or 0.0)


def is_running() -> bool:
    with _RUN_LOCK:
        return _CURRENT_RUN is not None and _CURRENT_RUN.get("status") == "running"


def reconcile_interrupted() -> int:
    """Mark stranded `running` budget runs as failed after a server restart."""
    if not RUNS_DIR.is_dir():
        return 0
    with _RUN_LOCK:
        active_id = (
            _CURRENT_RUN.get("id")
            if _CURRENT_RUN is not None and _CURRENT_RUN.get("status") == "running"
            else ""
        )
    repaired = 0
    for p in sorted(RUNS_DIR.glob("[!.]*.json")):
        try:
            run = appstate.read_json(p, None, want=dict)
        except (ValueError, OSError):
            continue
        if not run or run.get("status") != "running":
            continue
        rid = run.get("id") or p.stem
        if active_id and rid == active_id:
            continue
        run["status"] = "failed"
        run["finished"] = _stamp()
        run["error"] = "interrupted by server restart"
        appstate.write_json(p, run)
        repaired += 1
    return repaired


def start_run(reg, guard: Callable[[], bool] | None = None) -> dict:
    """Start a budget run. `guard` returns True if blocked (probe/other run)."""
    global _CURRENT_RUN
    with _RUN_LOCK:
        if _CURRENT_RUN is not None and _CURRENT_RUN.get("status") == "running":
            raise ValueError("budget: a run is already in progress")
        if guard is not None and guard():
            raise ValueError("budget: blocked by an active probe or run")
        cfg = load_config()
        run_id = f"budget-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}"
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
            "device_minutes": 0.0,
            "proposals": [],
            "digest_path": "",
        }
        _CURRENT_RUN = run
        _save_run(run)
    # Selection + auto-approve outside the lock (may be slow but no blocking).
    try:
        cfg = load_config()
        baseline_cost = _total_cost_usd()
        started_mono = time.monotonic()
        chosen = select_pending(reg, cfg)
        approved_ids = []
        stopped_reason = ""
        for name, p in chosen:
            with _RUN_LOCK:
                if run.get("status") != "running":
                    stopped_reason = "aborted"
                    break
            cost_delta = max(0.0, _total_cost_usd() - baseline_cost)
            elapsed_min = max(0.0, (time.monotonic() - started_mono) / 60.0)
            run["cost_usd"] = round(cost_delta, 6)
            run["device_minutes"] = round(elapsed_min, 4)
            if cfg.cost_cap_usd > 0 and cost_delta >= cfg.cost_cap_usd:
                stopped_reason = "cost_cap"
                break
            if cfg.device_minutes_cap > 0 and elapsed_min >= cfg.device_minutes_cap:
                stopped_reason = "device_minutes_cap"
                break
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
        if not stopped_reason:
            cost_delta = max(0.0, _total_cost_usd() - baseline_cost)
            elapsed_min = max(0.0, (time.monotonic() - started_mono) / 60.0)
            run["cost_usd"] = round(cost_delta, 6)
            run["device_minutes"] = round(elapsed_min, 4)
        with _RUN_LOCK:
            if run.get("status") == "running":
                run["status"] = "done"
            elif run.get("status") == "aborted" and not stopped_reason:
                stopped_reason = "aborted"
            run["finished"] = _stamp()
            if stopped_reason:
                run["stopped_reason"] = stopped_reason
            snapshot = dict(run)
        # Write digest atomically.
        digest_name = f"{snapshot['started'][:10]}-{snapshot['id']}.md"
        digest_path = BUDGET_DIR / digest_name
        lines = [
            f"# Budget digest {snapshot['id']}",
            "",
            f"Status: {snapshot['status']}",
            f"Started: {snapshot['started']}",
            f"Finished: {snapshot['finished']}",
            f"Attempted: {snapshot['attempted']}",
            f"Auto-approved: {snapshot['approved']}",
            f"Cost USD: {snapshot['cost_usd']}",
            f"Device minutes: {snapshot['device_minutes']}",
        ]
        if snapshot.get("stopped_reason"):
            lines.append(f"Stopped reason: {snapshot['stopped_reason']}")
        lines.extend(["", "## Proposals"])
        for pr in snapshot["proposals"]:
            lines.append(f"- {pr['repo']}: {pr['id']} "
                         f"({'auto-approved' if pr['auto_approved'] else 'pending approval'})")
        _write_text_atomic(digest_path, "\n".join(lines) + "\n")
        with _RUN_LOCK:
            run["digest_path"] = str(digest_path)
            if run.get("status") == "aborted":
                run["stopped_reason"] = run.get("stopped_reason") or "aborted"
            _save_run(run)
        return run
    finally:
        with _RUN_LOCK:
            if _CURRENT_RUN is run:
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
