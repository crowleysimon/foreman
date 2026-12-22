"""Bounded continuous polish & bug-hunting autopilot for Foreman.

Controls opt-in autonomous execution with hard safety circuit breakers:
- `enabled: false` by default (explicit toggle on the Autopilot & Models page)
- `user_reserve_pct: 40.0` (dynamic OpenCode Go quota pacing with time-scaled
  monthly/weekly user reserve and flat 5-hour rolling headroom)
- `off_peak_only: false` (optional DeepSeek peak-window pause)
- `min_free_gb` (hard free-disk floor on `/home` / Development root)

Feeds Projects 1 & 2 via three bounded stages:
1. Scheduled `budget.run_once()` proposal triage (`daily` or `weekly`)
2. Priority `S1 -> S2 -> S3` pending bug-fix auto-dispatch
3. Idle `emulator-5554`-only probe hunting + automatic bundle critique
"""
from __future__ import annotations

import dataclasses
import math
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import appstate
import batch as batch_mod
import critique
import pricing
import probe
import proposals
import registry as registry_mod
from sweepbridge import advance, load_queue

AUTOPILOT_STATE_PATH: Path = appstate.FOREMAN_ROOT / "autopilot_state.json"
STATE_LOCK = threading.Lock()

_SEVERITY_RANK = {"S1": 0, "S2": 1, "S3": 2}
_WEEKDAYS = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}


@dataclass(frozen=True)
class AutopilotConfig:
    enabled: bool = False
    off_peak_only: bool = False
    user_reserve_pct: float = 40.0
    min_free_gb: float = 10.0
    dispatch_bugs: bool = True
    auto_approve_reviewed: bool = False
    schedule_budget: bool = True
    hunt_enabled: bool = True
    hunt_interval_hours: int = 24
    free_peak_shift: bool = True


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(now: datetime | None = None) -> str:
    return (now or _now_utc()).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        s = raw.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _validate_config(raw: dict) -> AutopilotConfig:
    base = AutopilotConfig()

    def _bool(key: str, default: bool) -> bool:
        val = raw.get(key, default)
        if not isinstance(val, bool):
            raise ValueError(f"autopilot.{key} must be a boolean")
        return val

    def _int(key: str, default: int, minimum: int = 0) -> int:
        val = raw.get(key, default)
        if isinstance(val, bool) or not isinstance(val, int) or val < minimum:
            raise ValueError(f"autopilot.{key} must be an integer >= {minimum}")
        return val

    def _float(key: str, default: float, minimum: float = 0.0, maximum: float | None = None) -> float:
        val = raw.get(key, default)
        if (isinstance(val, bool) or not isinstance(val, (int, float))
                or not math.isfinite(float(val)) or float(val) < minimum
                or (maximum is not None and float(val) > maximum)):
            bounds = f"between {minimum} and {maximum}" if maximum is not None else f">= {minimum}"
            raise ValueError(f"autopilot.{key} must be a finite number {bounds}")
        return float(val)

    return AutopilotConfig(
        enabled=_bool("enabled", base.enabled),
        off_peak_only=_bool("off_peak_only", base.off_peak_only),
        user_reserve_pct=_float("user_reserve_pct", base.user_reserve_pct, 0.0, 95.0),
        min_free_gb=_float("min_free_gb", base.min_free_gb, 1.0),
        dispatch_bugs=_bool("dispatch_bugs", base.dispatch_bugs),
        auto_approve_reviewed=_bool("auto_approve_reviewed", base.auto_approve_reviewed),
        schedule_budget=_bool("schedule_budget", base.schedule_budget),
        hunt_enabled=_bool("hunt_enabled", base.hunt_enabled),
        hunt_interval_hours=_int("hunt_interval_hours", base.hunt_interval_hours, 1),
        free_peak_shift=_bool("free_peak_shift", base.free_peak_shift),
    )


def load_config(path: Path | None = None) -> AutopilotConfig:
    cfg_path = path or registry_mod.CONFIG_PATH
    raw = appstate.read_json(cfg_path, {}, want=dict)
    ap = raw.get("autopilot") or {}
    if not isinstance(ap, dict):
        raise ValueError(f"{cfg_path}: autopilot must be an object")
    return _validate_config(ap)


def save_config(cfg: AutopilotConfig, path: Path | None = None) -> AutopilotConfig:
    cfg_path = path or registry_mod.CONFIG_PATH
    raw = appstate.read_json(cfg_path, {}, want=dict)
    raw["autopilot"] = dataclasses.asdict(cfg)
    appstate.write_json(cfg_path, raw)
    return cfg


def update_config(patch: dict, path: Path | None = None) -> AutopilotConfig:
    if not isinstance(patch, dict):
        raise ValueError("autopilot update must be an object")
    cur = dataclasses.asdict(load_config(path))
    allowed = set(cur.keys())
    merged = dict(cur)
    for k, v in patch.items():
        if k in allowed:
            merged[k] = v
    validated = _validate_config(merged)
    return save_config(validated, path)


def load_state() -> dict:
    raw = appstate.read_json(AUTOPILOT_STATE_PATH, {}, want=dict)
    return {
        "last_budget_period": str(raw.get("last_budget_period") or ""),
        "last_hunt": dict(raw.get("last_hunt") or {}),
        "last_hunt_sha": dict(raw.get("last_hunt_sha") or {}),
        "last_critiqued_bundle": dict(raw.get("last_critiqued_bundle") or {}),
    }


def save_state(st: dict) -> None:
    appstate.write_json(AUTOPILOT_STATE_PATH, st)


def update_state(mutator: Callable[[dict], None]) -> dict:
    """Thread-safe read-modify-write on `autopilot_state.json`."""
    with STATE_LOCK:
        st = load_state()
        mutator(st)
        save_state(st)
        return st


def disk_free_gb(path: Path | None = None) -> float:
    target = path or appstate.DEVELOPMENT_ROOT
    if not Path(target).exists():
        target = Path.home()
    return round(shutil.disk_usage(str(target)).free / (1024 ** 3), 2)


def _pure_head_sha(path: Path) -> str:
    """Full HEAD commit sha from normal loose/packed refs, or '' if unsure."""
    git_dir = Path(path) / ".git"
    try:
        if (not git_dir.is_dir()
                or (git_dir / "reftable").exists()
                or (git_dir / "commondir").exists()):
            return ""
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref: "):
            ref = head[5:].strip()
            ref_file = git_dir / ref
            if ref_file.is_file():
                sha = ref_file.read_text(encoding="utf-8").strip()
            else:
                sha = ""
                packed = git_dir / "packed-refs"
                if packed.is_file():
                    with packed.open("r", encoding="utf-8") as fh:
                        for line in fh:
                            stripped = line.strip()
                            if not stripped or stripped[0] in "#^":
                                continue
                            parts = stripped.split()
                            if len(parts) == 2 and parts[1] == ref:
                                sha = parts[0]
                                break
        else:
            sha = head
    except OSError:
        return ""
    if re.fullmatch(r"[0-9a-fA-F]{40}", sha):
        return sha.lower()
    return ""


def _repo_head_sha(path: Path) -> str:
    """Short HEAD sha for a git repo, or '' if unavailable.

    Normal repos answer from HEAD/refs without spawning git; unusual layouts
    (gitfile worktrees, reftable) fall back to `git rev-parse --short HEAD`.
    """
    p = Path(path)
    if not (p / ".git").exists():
        return ""
    full = _pure_head_sha(p)
    if full:
        return full[:7]
    try:
        out = subprocess.run(
            ["git", "-C", str(p), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
        return out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def today_usage(now: datetime | None = None) -> dict:
    """Actual tasks, total background sessions, and USD cost recorded today (UTC)."""
    import landing
    import repair

    day = (now or _now_utc()).astimezone(timezone.utc).strftime("%Y-%m-%d")
    tasks = 0
    sessions = 0
    free_tasks = 0
    free_sessions = 0
    cost = 0.0
    for bid in batch_mod.list_batches():
        try:
            b = batch_mod.load(bid)
        except ValueError:
            continue
        if not (b.started or "").startswith(day):
            continue
        for e in b.entries:
            if getattr(e, "model_tier", "") == "free":
                free_tasks += 1
                free_sessions += 1
            else:
                tasks += 1
                sessions += 1
            cost += float(e.cost or 0.0)
    for p in probe.load_all()[0]:
        if (p.started or "").startswith(day):
            sessions += 1
    for c in critique.load_all()[0]:
        if (c.started or "").startswith(day):
            if getattr(c, "model_tier", "") == "free":
                free_sessions += 1
            else:
                sessions += 1
    for r in repair.load_all()[0]:
        if (r.started or "").startswith(day):
            sessions += 1
    for lid in landing.list_landings():
        try:
            l = landing.load(lid)
        except ValueError:
            continue
        if not (l.started or "").startswith(day):
            continue
        if l.bundle:
            sessions += 1
        if l.review_id:
            sessions += 1
    return {
        "date": day,
        "tasks": tasks,
        "sessions": sessions,
        "free_tasks": free_tasks,
        "free_sessions": free_sessions,
        "cost_usd": round(cost, 4),
    }


def uses_opencode_go(reg) -> bool:
    """True when the configured executor or reviewer model uses the `opencode-go` provider."""
    if reg is None:
        return False
    models = [getattr(reg, "model", None)]
    eff_rev = getattr(reg, "effective_reviewer_model", None)
    if callable(eff_rev):
        models.append(eff_rev())
    else:
        models.append(getattr(reg, "reviewer_model", None))
    for m in models:
        if isinstance(m, dict) and str(m.get("providerID") or "").strip() == "opencode-go":
            return True
    return False


def gate_status(
    cfg: AutopilotConfig,
    reg=None,
    *,
    now: datetime | None = None,
    free_gb: float | None = None,
    quota_eval=None,
    client=None,
) -> tuple[bool, str]:
    """Return `(allowed, reason)` for full (paid) Autopilot execution."""
    if not cfg.enabled:
        return False, "disabled"
    when = now or _now_utc()
    avail = disk_free_gb() if free_gb is None else float(free_gb)
    if avail < cfg.min_free_gb:
        return False, f"paused: low disk ({avail:.1f} GiB < {cfg.min_free_gb:.1f} GiB)"
    if cfg.off_peak_only and pricing.is_peak(when):
        return False, "paused: overtime peak hours"
    if uses_opencode_go(reg):
        import quota
        qev = quota_eval if quota_eval is not None else quota.current_evaluation(
            client, user_reserve_pct=cfg.user_reserve_pct, now=when,
        )
        if not qev.paid_allowed:
            return False, f"paused: {qev.reason}"
    return True, "active"


def shift_mode(
    cfg: AutopilotConfig,
    reg=None,
    *,
    now: datetime | None = None,
    free_gb: float | None = None,
    quota_eval=None,
    client=None,
) -> tuple[str, str]:
    """Return `(mode, reason)` where `mode` is `"full"`, `"free_only"`, or `"paused"`.

    When paid work is paused (either by `off_peak_only` during DeepSeek peak
    hours, or by OpenCode Go quota pacing/unavailability when `uses_opencode_go(reg)`
    is True), shifts to `"free_only"` if `free_peak_shift` is enabled and at least
    one free model is available.
    """
    if not cfg.enabled:
        return "paused", "disabled"
    when = now or _now_utc()
    avail = disk_free_gb() if free_gb is None else float(free_gb)
    if avail < cfg.min_free_gb:
        return "paused", f"paused: low disk ({avail:.1f} GiB < {cfg.min_free_gb:.1f} GiB)"

    block_reason = ""
    if cfg.off_peak_only and pricing.is_peak(when):
        block_reason = "overtime peak hours"
    elif uses_opencode_go(reg):
        import quota
        qev = quota_eval if quota_eval is not None else quota.current_evaluation(
            client, user_reserve_pct=cfg.user_reserve_pct, now=when,
        )
        if not qev.paid_allowed:
            block_reason = qev.reason

    if block_reason:
        import model_pool
        pool = model_pool.effective_free_pool(reg) if reg is not None else ()
        if cfg.free_peak_shift and model_pool.has_available_free(pool, now=when):
            return "free_only", f"free-only: {block_reason}"
        return "paused", f"paused: {block_reason}"

    return "full", "active"


def budget_period_key(bcfg, *, now: datetime | None = None) -> str:
    when = (now or _now_utc()).astimezone(timezone.utc)
    if str(getattr(bcfg, "period", "weekly")).lower() == "daily":
        return f"daily:{when.strftime('%Y-%m-%d')}"
    iso = when.isocalendar()
    return f"weekly:{iso.year}-W{iso.week:02d}"


def budget_due(bcfg, state: dict, *, now: datetime | None = None) -> bool:
    when = (now or _now_utc()).astimezone(timezone.utc)
    key = budget_period_key(bcfg, now=when)
    if state.get("last_budget_period") == key:
        return False
    run_hour = int(getattr(bcfg, "run_hour_utc", 2))
    if when.hour < run_hour:
        return False
    if str(getattr(bcfg, "period", "weekly")).lower() == "daily":
        return True
    target_day = _WEEKDAYS.get(str(getattr(bcfg, "run_day", "saturday")).lower(), 5)
    return when.weekday() == target_day


def pick_bug_task(reg, busy: set[str]):
    """Pick the highest-priority pending bug task (`S1` > `S2` > `S3`) for an idle app."""
    candidates: list[tuple[int, str, object]] = []
    for repo in reg.names():
        entry = reg.apps.get(repo)
        if entry is None or not entry.package or repo in busy:
            continue
        for t in load_queue(repo):
            if t.status != "pending" or t.rule_id == proposals.PROPOSAL_RULE:
                continue
            if t.attempts >= 3:
                advance(repo, t.id, "blocked")
                continue
            rank = _SEVERITY_RANK.get(str(t.severity or "S3"), 3)
            candidates.append((rank, repo, t))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2].id))
    _, best_repo, best_task = candidates[0]
    return best_repo, best_task


def pick_small_bug_task(reg, busy: set[str]):
    """Pick the highest-priority pending bug task eligible for a free first attempt."""
    import model_pool

    if not getattr(reg, "free_dispatch", False):
        return None

    candidates: list[tuple[int, str, object]] = []
    for repo in reg.names():
        entry = reg.apps.get(repo)
        if entry is None or not entry.package or repo in busy:
            continue
        for t in load_queue(repo):
            if t.status != "pending" or t.rule_id == proposals.PROPOSAL_RULE:
                continue
            if t.attempts >= 3:
                advance(repo, t.id, "blocked")
                continue
            if not model_pool.is_small_task(repo, t):
                continue
            if model_pool.has_failed_free_attempt(repo, t.id):
                continue
            rank = _SEVERITY_RANK.get(str(t.severity or "S3"), 3)
            candidates.append((rank, repo, t))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2].id))
    _, best_repo, best_task = candidates[0]
    return best_repo, best_task


MAX_HUNT_RETRIES_PER_SHA = 2
HUNT_RETRY_BACKOFF_S = 1800.0


def pick_hunt_candidate(
    reg,
    busy: set[str],
    state: dict,
    cfg: AutopilotConfig,
    *,
    now: datetime | None = None,
) -> str | None:
    """Pick the stalest idle app not probed within `hunt_interval_hours`."""
    if not cfg.hunt_enabled:
        return None
    when = (now or _now_utc()).astimezone(timezone.utc)
    cutoff = when - timedelta(hours=cfg.hunt_interval_hours)
    last_hunt = state.get("last_hunt") or {}
    last_hunt_sha = state.get("last_hunt_sha") or {}

    all_probes = probe.load_all()[0]
    newest_probe: dict[str, str] = {}
    failed_by_sha: dict[tuple[str, str], list] = {}
    for p in all_probes:
        prev = newest_probe.get(p.app, "")
        if (p.started or "") > prev:
            newest_probe[p.app] = p.started or ""
        if p.status == "failed" and getattr(p, "build_sha", ""):
            failed_by_sha.setdefault((p.app, p.build_sha), []).append(p)

    stale: list[tuple[str, str]] = []
    failed_repos = {app for app, _sha in failed_by_sha}
    for repo in reg.names():
        entry = reg.apps.get(repo)
        if entry is None or not entry.package or repo in busy:
            continue
        if not Path(entry.path).is_dir():
            continue
        # HEAD is only consulted when it can change the answer: either a
        # previous hunt stamped a sha to compare against, or a failed probe
        # exists for this repo. Skipping the fork otherwise saves one git
        # process per idle app on every autopilot tick.
        head_sha = ""
        if last_hunt_sha.get(repo) or repo in failed_repos:
            head_sha = _repo_head_sha(entry.path)
        if head_sha and last_hunt_sha.get(repo) == head_sha:
            continue
        sha_fails = failed_by_sha.get((repo, head_sha), []) if head_sha else []
        if len(sha_fails) >= MAX_HUNT_RETRIES_PER_SHA:
            continue
        if len(sha_fails) == 1:
            last_fail_iso = max(
                (getattr(p, "finished", "") or p.started or "") for p in sha_fails
            )
            last_attempt_iso = max(last_fail_iso, str(last_hunt.get(repo) or ""))
            last_attempt_dt = _parse_iso(last_attempt_iso)
            if last_attempt_dt is not None and (when - last_attempt_dt).total_seconds() < HUNT_RETRY_BACKOFF_S:
                continue
            stale.append((last_attempt_iso, repo))
            continue
        last_iso = max(str(last_hunt.get(repo) or ""), newest_probe.get(repo, ""))
        last_dt = _parse_iso(last_iso)
        if last_dt is not None and last_dt > cutoff:
            continue
        stale.append((last_iso, repo))
    if not stale:
        return None
    stale.sort(key=lambda x: (x[0], x[1]))
    return stale[0][1]


def pick_critique_candidate(
    reg,
    busy: set[str],
    state: dict,
    *,
    latest_bundle_fn: Callable[[str], tuple[str, object] | None] | None = None,
    critiques: list | None = None,
    latest_bundles: dict[str, tuple[str, object]] | None = None,
):
    """Pick an idle app whose latest run bundle has not yet completed a critique."""
    last_crit = state.get("last_critiqued_bundle") or {}
    all_crits = critique.load_all()[0] if critiques is None else critiques
    active_or_done: set[tuple[str, str]] = set()
    failed_counts: dict[tuple[str, str], int] = {}
    for c in all_crits:
        if not c.bundle:
            continue
        key = (c.repo, c.bundle)
        if c.status in ("queued", "running", "parked", "done"):
            active_or_done.add(key)
        elif c.status == "failed":
            failed_counts[key] = failed_counts.get(key, 0) + 1
    for repo in reg.names():
        entry = reg.apps.get(repo)
        if entry is None or not entry.package or repo in busy:
            continue
        if latest_bundles is not None:
            latest = latest_bundles.get(repo)
        elif latest_bundle_fn is not None:
            latest = latest_bundle_fn(repo)
        else:
            latest = None
        if latest is None:
            continue
        rid, bundle = latest
        key = (repo, rid)
        if key in active_or_done:
            continue
        if last_crit.get(repo) == rid and failed_counts.get(key, 0) == 0:
            continue
        if failed_counts.get(key, 0) >= 2:
            continue
        return repo, rid, bundle
    return None


def prune_due(
    state: dict,
    *,
    interval_hours: int = 24,
    now: datetime | None = None,
) -> bool:
    """True when automated artifact pruning has not run within `interval_hours`."""
    last_iso = str((state or {}).get("last_prune") or "").strip()
    if not last_iso:
        return True
    last_dt = _parse_iso(last_iso)
    if last_dt is None:
        return True
    when = (now or _now_utc()).astimezone(timezone.utc)
    return (when - last_dt).total_seconds() >= max(1, int(interval_hours)) * 3600.0
