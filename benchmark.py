"""Foreman-native model benchmark: same tasks, same base tree, real checks.

For every task x model x trial this checks out the repo's base commit into a
detached git worktree, sends the same brief the dispatcher would send, then
runs the real proof and gate steps with the same feedback retries and plan-task
handling. It records session token usage, metered price estimates, wall/agent
time, final outcome (done/rejected/failed/parked), and OpenCode Go quota
changes so subscription-plan models are compared with their real plan impact,
not only their list-price equivalent.

Worktrees are isolated and removed after each trial; the source repo, its
queue, and production usage telemetry are never mutated.
"""
from __future__ import annotations

import dataclasses
import fcntl
import hashlib
import json
import math
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Sequence

import appstate
import dispatch
import kotlin_ast_lint
import model_pool
import pricing
import quota
import registry
import runner
import session_runner
import slop_lint
import store
import usage as usage_mod
from fixqueue import task_source
from gate import run_gate
from proof import verify
from runner import (AlreadyFixed, GIT_TIMEOUT_S, format_commit_message,
                    prove_from_tree, run_gradle)
from sweepbridge import Task, load_queue

BENCH_DIR: Path = appstate.data_path("benchmarks")
SUITE_DIR: Path = Path(__file__).resolve().parent / "config" / "benchmark_suites"
REPO_ROOT_TOKEN = "{{REPO_ROOT}}"
POLL_INTERVAL_S = 1.0
TURN_TIMEOUT_S = 900.0
UNAVAILABLE_GRACE_S = 60.0
DEFAULT_MAX_ATTEMPTS = 1
DEFAULT_MAX_COST_USD = 4.0
DEFAULT_WEIGHTS = {"cost": 0.35, "correctness": 0.50, "speed": 0.15}
RANK_BYS = ("overall", "cost", "correctness", "speed")


def normalize_weights(weights: dict | None = None) -> dict[str, float]:
    """Validate score weights and normalise them to sum to 1."""
    if weights is None:
        return dict(DEFAULT_WEIGHTS)
    if not isinstance(weights, dict):
        raise ValueError("weights must be a mapping of cost/correctness/speed")
    clean: dict[str, float] = {}
    for key in ("cost", "correctness", "speed"):
        if key not in weights:
            raise ValueError(f"weights missing {key!r}")
        value = weights[key]
        if isinstance(value, bool):
            raise ValueError(f"weight {key!r} must be a number")
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"weight {key!r} must be a number") from exc
        if not (math.isfinite(number) and number >= 0):
            raise ValueError(f"weight {key!r} must be a finite non-negative number")
        clean[key] = number
    total = sum(clean.values())
    if total <= 0:
        raise ValueError("weights must sum to more than zero")
    return {k: round(v / total, 6) for k, v in clean.items()}


def free_weights_for(weights: dict[str, float]) -> dict[str, float]:
    """Re-normalise weights for free models (cost excluded)."""
    corr = float(weights.get("correctness", 0.0))
    speed = float(weights.get("speed", 0.0))
    total = corr + speed
    if total <= 0:
        return {"cost": 0.0, "correctness": 1.0, "speed": 0.0}
    return {
        "cost": 0.0,
        "correctness": round(corr / total, 6),
        "speed": round(speed / total, 6),
    }


def parse_weights(raw: str) -> dict[str, float]:
    """Parse `cost=0.5,correctness=0.35,speed=0.15`."""
    values: dict[str, float] = {}
    for part in str(raw).split(","):
        item = part.strip()
        if not item:
            continue
        if "=" not in item:
            raise ValueError(f"bad weight {item!r}; expected key=value")
        key, _, number = item.partition("=")
        key = key.strip().lower()
        if key not in ("cost", "correctness", "speed"):
            raise ValueError(f"unknown score weight {key!r}")
        if key in values:
            raise ValueError(f"duplicate score weight {key!r}")
        try:
            values[key] = float(number.strip())
        except ValueError as exc:
            raise ValueError(f"bad weight for {key!r}: {number!r}") from exc
    return normalize_weights(values)


@dataclass(frozen=True)
class SuiteCase:
    id: str
    repo: str
    base_sha: str
    task: Task
    brief_template: str = ""
    category: str = ""
    difficulty: str = ""
    repo_path: Path | None = None


@dataclass(frozen=True)
class TrialResult:
    run_id: str
    model: str
    plan: str                       # metered | opencode-go | free
    task_id: str
    task_source: str
    trial: int
    status: str                     # done | rejected | failed | parked | timeout | error
    success: bool
    attempts: int
    note: str
    session_id: str
    agent_ms: int
    total_ms: int
    input_tokens: int
    output_tokens: int
    reasoning_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    recorded_cost_usd: float
    estimated_cost_usd: float | None
    rate_known: bool
    proof_ok: bool | None
    gate_ok: bool | None
    files_changed: tuple[str, ...]
    quota_before: dict
    quota_after: dict
    quota_delta: dict
    diff_stat: str = ""
    patch_path: str = ""
    repo: str = ""
    base_sha: str = ""
    case_id: str = ""


def _safe(value: str) -> str:
    out = "".join(c if c.isalnum() or c in "-_." else "-" for c in str(value))
    return out.strip("-") or "case"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, timeout=GIT_TIMEOUT_S)


def list_suites() -> list[str]:
    if not SUITE_DIR.is_dir():
        return []
    return sorted(p.stem for p in SUITE_DIR.glob("*.json") if p.is_file())


def _resolve_suite_path(name_or_path: str | Path) -> Path:
    raw = str(name_or_path).strip()
    if not raw:
        raise ValueError("suite name or path cannot be empty")
    direct = Path(raw).expanduser()
    if direct.is_file():
        return direct
    for candidate in (SUITE_DIR / f"{raw}.json", SUITE_DIR / raw):
        if candidate.is_file():
            return candidate
    available = list_suites()
    hint = f" (available: {', '.join(available)})" if available else ""
    raise ValueError(f"benchmark suite not found: {raw!r}{hint}")


def task_to_dict(task: Task) -> dict:
    return {
        "id": task.id,
        "repo": task.repo,
        "rule_id": task.rule_id,
        "severity": task.severity,
        "finding_id": task.finding_id,
        "summary": task.summary,
        "evidence": [list(e) for e in (task.evidence or ())],
    }


def _task_from_dict(raw: dict) -> Task:
    if not isinstance(raw, dict):
        raise ValueError("suite case task must be an object")
    for field in ("id", "repo", "rule_id", "severity", "finding_id", "summary"):
        if field not in raw:
            raise ValueError(f"suite case task missing {field!r}")
    evidence_raw = raw.get("evidence") or []
    evidence = tuple(tuple(str(x) for x in item) for item in evidence_raw)
    return Task(
        id=str(raw["id"]),
        repo=str(raw["repo"]),
        rule_id=str(raw["rule_id"]),
        severity=str(raw["severity"]),
        finding_id=str(raw["finding_id"]),
        summary=str(raw["summary"]),
        evidence=evidence,
        attempts=0,
        status="pending",
    )


def load_suite(name_or_path: str | Path) -> tuple[dict, list[SuiteCase], str]:
    """Load a frozen, reproducible benchmark suite and return (meta, cases, sha256)."""
    path = _resolve_suite_path(name_or_path)
    raw_bytes = path.read_bytes()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"invalid suite JSON {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("cases"), list):
        raise ValueError(f"suite {path} must be a JSON object with a 'cases' list")
    cases: list[SuiteCase] = []
    seen_ids: set[str] = set()
    for idx, entry in enumerate(data["cases"]):
        if not isinstance(entry, dict):
            raise ValueError(f"suite {path}: case {idx} must be an object")
        for field in ("id", "repo", "base_sha", "task"):
            if not entry.get(field):
                raise ValueError(f"suite {path}: case {idx} missing {field!r}")
        cid = str(entry["id"])
        if cid in seen_ids:
            raise ValueError(f"suite {path}: duplicate case id {cid!r}")
        seen_ids.add(cid)
        task = _task_from_dict(entry["task"])
        rpath = Path(entry["repo_path"]).expanduser() if entry.get("repo_path") else None
        cases.append(SuiteCase(
            id=cid,
            repo=str(entry["repo"]),
            base_sha=str(entry["base_sha"]).strip(),
            task=task,
            brief_template=str(entry.get("brief_template") or ""),
            category=str(entry.get("category") or ""),
            difficulty=str(entry.get("difficulty") or ""),
            repo_path=rpath,
        ))
    if not cases:
        raise ValueError(f"suite {path} has no cases")
    meta = {
        "name": str(data.get("name") or path.stem),
        "description": str(data.get("description") or ""),
        "version": int(data.get("version") or 1),
        "path": str(path),
    }
    return meta, cases, digest


def select_tasks(repo: str, task_ids: Sequence[str] = (), *,
                 source: str = "", limit: int = 0) -> list[Task]:
    """Pending queue tasks by default, or the exact ids named in order."""
    tasks = load_queue(repo)
    if task_ids:
        by_id = {t.id: t for t in tasks}
        missing = [tid for tid in task_ids if tid not in by_id]
        if missing:
            raise ValueError(f"{repo}: no queued task(s): {', '.join(missing)}")
        selected = [by_id[tid] for tid in task_ids]
    else:
        selected = [t for t in tasks if t.status == "pending"]
    if source:
        selected = [t for t in selected if task_source(t) == source]
    if limit and int(limit) > 0:
        selected = selected[:int(limit)]
    if not selected:
        detail = f" from source {source!r}" if source else ""
        raise ValueError(f"{repo}: no matching tasks{detail}")
    return selected


def resolve_base(repo_path: Path, base_ref: str = "HEAD") -> str:
    res = _git(Path(repo_path), "rev-parse", "--verify", f"{base_ref}^{{commit}}")
    if res.returncode != 0:
        raise ValueError(
            f"{repo_path}: cannot resolve base {base_ref!r}: "
            f"{(res.stderr or res.stdout).strip()}")
    return res.stdout.strip()


def make_worktree(source: Path, dest: Path, base_sha: str) -> None:
    """A detached worktree at exactly `base_sha`, leaving the source untouched.

    Copies gitignored `local.properties` (e.g. Android `sdk.dir`) when present
    so Gradle runs without mutating tracked state or dirtying `git status`.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        ["git", "-C", str(source), "worktree", "add", "--detach",
         str(dest), base_sha],
        capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
    if res.returncode != 0:
        raise ValueError(
            f"git worktree add failed for {dest}: "
            f"{(res.stderr or res.stdout).strip()}")
    local_props = Path(source) / "local.properties"
    dest_props = Path(dest) / "local.properties"
    if (local_props.is_file() and not dest_props.exists()
            and _git(source, "check-ignore", "-q", "local.properties").returncode == 0):
        shutil.copy2(local_props, dest_props)


def remove_worktree(source: Path, dest: Path) -> None:
    if dest.exists():
        res = subprocess.run(
            ["git", "-C", str(source), "worktree", "remove", "--force",
             str(dest)],
            capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
        if res.returncode != 0:
            shutil.rmtree(dest, ignore_errors=True)
    runner.prune_worktrees(source)


def _worktree_source_repo(worktree: Path) -> Path | None:
    """Resolve the source git repository for a linked worktree, if readable."""
    dot_git = worktree / ".git"
    if not dot_git.is_file():
        return None
    try:
        first = dot_git.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not first.startswith("gitdir:"):
        return None
    gitdir = Path(first.partition(":")[2].strip())
    if not gitdir.is_absolute():
        gitdir = (worktree / gitdir).resolve()
    commondir = gitdir / "commondir"
    if commondir.is_file():
        try:
            common = (gitdir / commondir.read_text(encoding="utf-8").strip()).resolve()
            if common.name == ".git":
                return common.parent
        except OSError:
            pass
    if len(gitdir.parts) >= 3 and gitdir.parts[-3:-1] == (".git", "worktrees"):
        return gitdir.parents[2]
    return None


def prune_orphan_worktrees(repo_paths: Sequence[Path],
                           bench_dir: Path | None = None) -> int:
    """Prune stale git worktree metadata and orphaned `BENCH_DIR` worktrees.

    Preserves runs whose `result.json` records `keep_worktrees: true`.
    """
    seen_repos: set[Path] = set()
    for raw in repo_paths:
        rpath = Path(raw)
        if rpath not in seen_repos:
            seen_repos.add(rpath)
            runner.prune_worktrees(rpath)

    root = Path(bench_dir) if bench_dir is not None else Path(BENCH_DIR)
    if not root.is_dir():
        return 0

    removed = 0
    for run_dir in sorted(root.iterdir()):
        if not run_dir.is_dir():
            continue
        result_file = run_dir / "result.json"
        if result_file.is_file():
            try:
                meta = appstate.read_json(result_file, None, want=dict)
            except (OSError, ValueError):
                meta = None
            if isinstance(meta, dict) and (
                meta.get("keep_worktrees") is True
                or meta.get("status") == "running"
            ):
                continue
        lock_file = run_dir / ".lock"
        lock_fh = None
        if lock_file.is_file():
            try:
                lock_fh = lock_file.open("rb")
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                if lock_fh is not None:
                    lock_fh.close()
                continue
        try:
            work_root = run_dir / "worktrees"
            if not work_root.is_dir():
                continue
            for wt in sorted(work_root.iterdir()):
                if not wt.is_dir():
                    continue
                src = _worktree_source_repo(wt)
                if src is not None and (src / ".git").exists():
                    remove_worktree(src, wt)
                    seen_repos.add(src)
                else:
                    shutil.rmtree(wt, ignore_errors=True)
                removed += 1
            try:
                work_root.rmdir()
            except OSError:
                pass
        finally:
            if lock_fh is not None:
                try:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                lock_fh.close()
    return removed


def _quota_snapshot(client) -> dict:
    try:
        go, _err = quota.fetch_limits(client, force=True)
    except Exception:                                      # noqa: BLE001
        return {}
    if not isinstance(go, dict):
        return {}
    out: dict[str, float] = {}
    for name in ("rolling", "weekly", "monthly"):
        win = go.get(name)
        if isinstance(win, dict):
            out[name] = round(store.safe_float(win.get("percent"), default=0.0, min_value=0.0), 4)
    return out


def _quota_delta(before: dict, after: dict) -> dict:
    if not before or not after:
        return {}
    return {name: round(after[name] - before[name], 4)
            for name in ("rolling", "weekly", "monthly")
            if name in before and name in after}


def _session_usage(client, sid: str) -> dict:
    session: dict = {}
    if sid:
        try:
            session = client.session(sid) or {}
        except Exception:                                  # noqa: BLE001
            session = {}
    extracted = usage_mod.extract_session_tokens(session)
    return {
        "input_tokens": extracted["input_tokens"],
        "output_tokens": extracted["output_tokens"],
        "reasoning_tokens": extracted["reasoning_tokens"],
        "cache_read_tokens": extracted["cache_read_tokens"],
        "cache_write_tokens": extracted["cache_write_tokens"],
        "recorded_cost_usd": round(extracted["cost_usd"], 6),
    }


def _estimate_cost(usage_row: dict, rates: dict | None) -> float | None:
    if not isinstance(rates, dict):
        return None
    tokens = {
        "input": usage_row.get("input_tokens", 0),
        "output": usage_row.get("output_tokens", 0),
        "reasoning": usage_row.get("reasoning_tokens", 0),
        "cache_read": usage_row.get("cache_read_tokens", 0),
        "cache_write": usage_row.get("cache_write_tokens", 0),
    }
    return round(usage_mod.estimate_cost(tokens, rates), 6)


def _trial_spend_usd(result: TrialResult) -> float:
    if result.plan == "free":
        return 0.0
    if result.recorded_cost_usd > 0:
        return result.recorded_cost_usd
    return result.estimated_cost_usd or 0.0


def _interrupt(client, sid: str) -> None:
    if not sid:
        return
    try:
        client.interrupt(sid)
    except Exception:                                      # noqa: BLE001
        pass


def _wait_for_turn(client, sid: str, poll_interval_s: float,
                   timeout_s: float) -> tuple[str, str]:
    res = session_runner.wait_for_turn(
        client,
        sid,
        timeout_s=max(0.1, float(timeout_s)),
        poll_interval_s=max(0.001, float(poll_interval_s)),
        unavailable_grace_s=UNAVAILABLE_GRACE_S,
        interrupt_on_park=True,
        interrupt_on_timeout=True,
    )
    if res.state == "failed":
        kind = "error" if model_pool.is_quota_error(res.note) else "failed"
        return kind, res.note[:300]
    if res.state == "service_unavailable":
        return "error", res.note[:300]
    return res.state, res.note[:300]


def _changed_files(worktree: Path, base_sha: str = "") -> tuple[str, ...]:
    ref = base_sha or "HEAD~1"
    res = _git(worktree, "diff", "--name-only", ref)
    if res.returncode != 0:
        return ()
    return tuple(line.strip() for line in res.stdout.splitlines() if line.strip())


def _diff_text(worktree: Path, base_sha: str = "") -> str:
    ref = base_sha or "HEAD~1"
    res = _git(worktree, "-c", "color.ui=false", "diff", ref)
    return res.stdout if res.returncode == 0 else ""


def _tier2a_feedback(blockers: Sequence, *, include_marker_hint: bool = False) -> str:
    lines = [
        "The deterministic anti-slop check (Tier 2a) found blocker(s). "
        "Fix every blocker below, then stop.",
    ]
    if include_marker_hint:
        lines.append("Leave .foreman-test naming the covering test, as before.")
    for f in blockers[:10]:
        loc = f"{f.file}:{f.line}" if f.line else f.file
        lines.append(f"- [{f.rule_id}] {loc}: {f.summary}")
    return "\n".join(lines)


def _check_tier2a(worktree: Path, base_sha: str,
                  files_changed: tuple[str, ...],
                  *, include_marker_hint: bool = False) -> tuple[bool, str, str]:
    changed = files_changed or _changed_files(worktree, base_sha)
    diff_text = _diff_text(worktree, base_sha)
    slop_report = slop_lint.check_diff(diff_text, changed)
    ast_report = kotlin_ast_lint.check_files(worktree, changed)
    combined_blockers = slop_report.blockers + ast_report.blockers
    if not combined_blockers:
        return True, "", ""
    parts = [p for p in (
        slop_report.summary if not slop_report.passed else "",
        ast_report.summary if not ast_report.passed else "",
    ) if p]
    note = f"slop: {'; '.join(parts)}"[:300]
    feedback = _tier2a_feedback(
        combined_blockers, include_marker_hint=include_marker_hint)
    return False, note, feedback


def _diff_stat(worktree: Path, base_sha: str) -> str:
    if not base_sha:
        return ""
    res = _git(worktree, "diff", "--shortstat", base_sha)
    return res.stdout.strip() if res.returncode == 0 else ""


def _write_patch(worktree: Path, base_sha: str, patch_path: Path | None) -> str:
    if not base_sha or patch_path is None:
        return ""
    res = _git(worktree, "diff", base_sha)
    if res.returncode != 0 or not res.stdout.strip():
        return ""
    patch_path.parent.mkdir(parents=True, exist_ok=True)
    patch_path.write_text(res.stdout, encoding="utf-8")
    return str(patch_path)


def _evaluate_plan_gate(task: Task, worktree: Path,
                        run: Callable, base_sha: str = "") -> dict:
    dirty = _git(worktree, "status", "--porcelain").stdout
    if not dirty.strip():
        return {
            "status": "retry",
            "note": "no change landed: the plan task made no edit",
            "feedback": dispatch.plan_feedback(no_change=True),
            "gate_ok": None,
        }
    try:
        subprocess.run(["git", "-C", str(worktree), "add", "-A"],
                       check=True, capture_output=True, timeout=GIT_TIMEOUT_S)
        subprocess.run(
            ["git", "-C", str(worktree), "commit", "-qm",
             format_commit_message(task.repo, task.id, task.summary)],
            check=True, capture_output=True, timeout=GIT_TIMEOUT_S)
        files_changed = _changed_files(worktree, base_sha)
        lint_ok, lint_note, lint_feedback = _check_tier2a(
            Path(worktree), base_sha, files_changed)
        if not lint_ok:
            return {
                "status": "retry",
                "note": lint_note,
                "feedback": lint_feedback,
                "gate_ok": False,
                "files_changed": files_changed,
            }
        gate = run_gate(Path(worktree), run)
    except Exception as exc:                               # noqa: BLE001
        dispatch.restore_worktree(Path(worktree))
        return {"status": "failed",
                "note": f"{type(exc).__name__}: {exc}"[:300],
                "feedback": "", "gate_ok": False}
    if gate.passed:
        return {"status": "done",
                "note": "full-suite gate passed (no covering test)",
                "feedback": "", "gate_ok": True,
                "files_changed": files_changed}
    return {
        "status": "retry",
        "note": f"gate: {gate.reason}"[:300],
        "feedback": dispatch.plan_feedback(gate=gate),
        "gate_ok": False,
        "files_changed": files_changed,
    }


def _reset_mixed_to_base(worktree: Path, base_sha: str) -> None:
    """Rewind HEAD to `base_sha` while keeping working-tree edits for the next retry."""
    if not base_sha:
        return
    head = _git(worktree, "rev-parse", "HEAD")
    if head.returncode == 0 and head.stdout.strip() != base_sha:
        _git(worktree, "reset", "--mixed", base_sha)


def run_trial(client, *, repo: str, task: Task, model_key: str,
              model_ref: dict, worktree: Path, run: Callable = run_gradle,
              ref_prices: dict | None = None, live_prices: dict | None = None,
              run_id: str = "", trial: int = 1, base_sha: str = "",
              patch_path: Path | None = None, brief_template: str = "",
              case_id: str = "",
              max_attempts: int = DEFAULT_MAX_ATTEMPTS,
              poll_interval_s: float = POLL_INTERVAL_S,
              turn_timeout_s: float = TURN_TIMEOUT_S) -> TrialResult:
    """Run one task on one model in an isolated worktree."""
    started = time.monotonic()
    price = pricing.rates_for(model_key, ref_prices or {}, live_prices or {})
    rates = price["rates"] if isinstance(price, dict) else None
    plan = pricing.plan_for(model_key, rates)
    track_quota = plan == "opencode-go"
    quota_before = _quota_snapshot(client) if track_quota else {}
    if not base_sha:
        base_sha = resolve_base(Path(worktree), "HEAD")
    sid = ""
    status = "failed"
    note = ""
    attempts = 0
    agent_ms = 0
    proof_ok: bool | None = None
    gate_ok: bool | None = None
    files_changed: tuple[str, ...] = ()
    diff_stat = ""
    saved_patch = ""
    try:
        sid = client.create_session(
            Path(worktree),
            f"foreman benchmark: {repo} {task.id} {model_key}",
            model=model_ref, permissions=dispatch.PERMISSIONS)
        prompt_text = (
            brief_template.replace(REPO_ROOT_TOKEN, str(Path(worktree)))
            if brief_template else dispatch.brief_for(task, Path(worktree))
        )
        client.prompt(sid, prompt_text)
        attempt_limit = max(1, int(max_attempts))
        for attempt in range(1, attempt_limit + 1):
            attempts = attempt
            turn_started = time.monotonic()
            turn_state, turn_note = _wait_for_turn(
                client, sid, poll_interval_s, turn_timeout_s)
            agent_ms += max(0, int(round(
                (time.monotonic() - turn_started) * 1000)))
            if turn_state in ("parked", "timeout", "failed", "error"):
                status = turn_state
                note = turn_note
                break
            feedback = ""
            if dispatch.plan_gate_only(task, Path(worktree)):
                outcome = _evaluate_plan_gate(
                    task, Path(worktree), run, base_sha=base_sha)
                gate_ok = outcome.get("gate_ok", gate_ok)
                if outcome.get("files_changed"):
                    files_changed = tuple(outcome["files_changed"])
                if outcome["status"] == "done":
                    status = "done"
                    note = outcome["note"]
                    break
                if outcome["status"] == "failed":
                    status = "failed"
                    note = outcome["note"]
                    break
                feedback = outcome["feedback"]
                note = outcome["note"]
            else:
                try:
                    proof = prove_from_tree(
                        repo, task.id, Path(worktree), run,
                        scope=dispatch.scope_for_task(task),
                        commit_title=task.summary)
                    verdict = verify(proof)
                    proof_ok = verdict.ok
                    files_changed = (
                        _changed_files(Path(worktree), base_sha)
                        or tuple(getattr(proof, "files_changed", ()) or ()))
                    if verdict.ok:
                        lint_ok, lint_note, lint_feedback = _check_tier2a(
                            Path(worktree), base_sha, files_changed,
                            include_marker_hint=True)
                        if not lint_ok:
                            gate_ok = False
                            feedback = lint_feedback
                            note = lint_note
                        else:
                            gate = run_gate(Path(worktree), run)
                            gate_ok = gate.passed
                            if gate.passed:
                                status = "done"
                                note = "proof and gate passed"
                                break
                            feedback = dispatch.build_feedback(proof, verdict, gate)
                            note = f"gate: {gate.reason}"[:300]
                    else:
                        feedback = dispatch.build_feedback(proof, verdict, None)
                        note = "; ".join(verdict.failures)[:300]
                except AlreadyFixed as exc:
                    status = "rejected"
                    note = str(exc)[:300]
                    break
                except Exception as exc:                   # noqa: BLE001
                    dispatch.restore_worktree(Path(worktree))
                    status = "failed"
                    note = f"{type(exc).__name__}: {exc}"[:300]
                    break
            if attempt >= attempt_limit:
                status = "failed"
                note = note or "exhausted attempts"
                break
            _reset_mixed_to_base(Path(worktree), base_sha)
            try:
                client.prompt(sid, feedback)
            except Exception as exc:                       # noqa: BLE001
                status = "failed"
                note = f"feedback prompt failed: {type(exc).__name__}: {exc}"[:300]
                break
    except Exception as exc:                               # noqa: BLE001
        status = "error"
        note = f"{type(exc).__name__}: {exc}"[:300]
    finally:
        if status in ("parked", "timeout", "error"):
            _interrupt(client, sid)
        quota_after = _quota_snapshot(client) if track_quota else {}
        usage_row = _session_usage(client, sid)
        changed = _changed_files(Path(worktree), base_sha)
        if status == "done" or changed:
            files_changed = changed or files_changed
            diff_stat = _diff_stat(Path(worktree), base_sha)
            saved_patch = _write_patch(Path(worktree), base_sha, patch_path)
    total_ms = max(0, int(round((time.monotonic() - started) * 1000)))
    return TrialResult(
        run_id=run_id,
        model=model_key,
        plan=plan,
        task_id=task.id,
        task_source=task_source(task),
        trial=trial,
        status=status,
        success=status == "done",
        attempts=attempts,
        note=note,
        session_id=sid,
        agent_ms=agent_ms,
        total_ms=total_ms,
        input_tokens=usage_row["input_tokens"],
        output_tokens=usage_row["output_tokens"],
        reasoning_tokens=usage_row["reasoning_tokens"],
        cache_read_tokens=usage_row["cache_read_tokens"],
        cache_write_tokens=usage_row["cache_write_tokens"],
        recorded_cost_usd=usage_row["recorded_cost_usd"],
        estimated_cost_usd=_estimate_cost(usage_row, rates),
        rate_known=rates is not None,
        proof_ok=proof_ok,
        gate_ok=gate_ok,
        files_changed=files_changed,
        quota_before=quota_before,
        quota_after=quota_after,
        quota_delta=_quota_delta(quota_before, quota_after),
        diff_stat=diff_stat,
        patch_path=saved_patch,
        repo=repo,
        base_sha=base_sha,
        case_id=case_id or task.id,
    )


def _quota_sum(rows: Sequence[TrialResult]) -> dict:
    keys = ("rolling", "weekly", "monthly")
    total = {k: 0.0 for k in keys}
    seen = False
    for r in rows:
        if r.quota_delta:
            seen = True
            for k in keys:
                total[k] += float(r.quota_delta.get(k, 0.0))
    return {k: round(v, 4) for k, v in total.items()} if seen else {}


def _cost_rank_key(row: dict) -> tuple:
    value = row.get("cost_per_success_usd")
    return (1, 0.0) if value is None else (0, value)


def _speed_rank_key(row: dict) -> tuple:
    value = row.get("agent_ms_per_success")
    return (1, 0) if value is None else (0, value)


def _metric_rank_key(metric: str, row: dict) -> tuple:
    if metric == "overall":
        return (-row.get("overall_score", 0.0),)
    if metric == "correctness":
        return (-row.get("correctness_score", 0.0),)
    if metric == "cost":
        return _cost_rank_key(row)
    return _speed_rank_key(row)


def _assign_rank(rows: list[dict], metric: str) -> None:
    ordered = sorted(rows, key=lambda r: (
        _metric_rank_key(metric, r), r.get("model", "")))
    last_key = None
    rank = 0
    for index, row in enumerate(ordered, 1):
        key = _metric_rank_key(metric, row)
        if index == 1 or key != last_key:
            rank = index
        row.setdefault("ranks", {})[metric] = rank
        last_key = key


def _positive(values: list[float]) -> float | None:
    positives = [v for v in values if v is not None and v > 0]
    return min(positives) if positives else None


def _score_group(rows: list[dict], weights: dict[str, float],
                 rank_by: str, *, is_free: bool = False) -> list[dict]:
    if not rows:
        return []
    cost_values = [m["cost_per_success_usd"] for m in rows
                   if m["cost_per_success_usd"] is not None]
    speed_values = [m["agent_ms_per_success"] for m in rows
                    if m["agent_ms_per_success"] is not None]
    best_cost = _positive(cost_values)
    best_speed = _positive(speed_values)
    for row in rows:
        cost = row["cost_per_success_usd"]
        if is_free:
            cost_score = 100.0 if row["successes"] > 0 else 0.0
        elif cost is None:
            cost_score = 0.0
        elif cost == 0 or best_cost is None:
            cost_score = 100.0
        else:
            cost_score = min(100.0, 100.0 * best_cost / cost)
        speed = row["agent_ms_per_success"]
        if speed is None:
            speed_score = 0.0
        elif speed == 0 or best_speed is None:
            speed_score = 100.0
        else:
            speed_score = min(100.0, 100.0 * best_speed / speed)
        correctness_score = 100.0 * row["success_rate"]
        row["cost_score"] = round(cost_score, 2)
        row["correctness_score"] = round(correctness_score, 2)
        row["speed_score"] = round(speed_score, 2)
        row["overall_score"] = round(
            weights["cost"] * row["cost_score"]
            + weights["correctness"] * row["correctness_score"]
            + weights["speed"] * row["speed_score"], 2)
        row["ranks"] = {}
    for metric in RANK_BYS:
        _assign_rank(rows, metric)
    effective_rank = "overall" if (is_free and rank_by == "cost") else rank_by
    for row in rows:
        row["rank"] = row["ranks"][effective_rank]
    rows.sort(key=lambda r: (
        _metric_rank_key(effective_rank, r), r.get("model", "")))
    return rows


def summarize_results(results: Sequence[TrialResult], *,
                      weights: dict | None = None,
                      rank_by: str = "overall") -> list[dict]:
    if rank_by not in RANK_BYS:
        raise ValueError(f"rank_by must be one of {', '.join(RANK_BYS)}")
    weights = normalize_weights(weights)
    groups: dict[str, list[TrialResult]] = {}
    for r in results:
        groups.setdefault(r.model, []).append(r)
    out: list[dict] = []
    for model, rows in groups.items():
        n = len(rows)
        successes = sum(1 for r in rows if r.success)
        first_try_successes = sum(
            1 for r in rows if r.success and r.attempts == 1)
        rejected = sum(1 for r in rows if r.status == "rejected")
        failed = sum(1 for r in rows if r.status == "failed")
        parked = sum(1 for r in rows if r.status == "parked")
        timed_out = sum(1 for r in rows if r.status == "timeout")
        errors = sum(1 for r in rows if r.status == "error")
        known_costs = [r.estimated_cost_usd for r in rows
                       if r.estimated_cost_usd is not None]
        total_estimated = round(sum(known_costs), 6) if known_costs else None
        avg_cost = (round(sum(known_costs) / len(known_costs), 6)
                    if known_costs else None)
        cost_per_success = (
            round(sum(known_costs) / successes, 6)
            if known_costs and successes else None)
        recorded_total = round(sum(r.recorded_cost_usd for r in rows), 6)
        quota_total = _quota_sum(rows)
        quota_per_success = (
            {k: round(v / successes, 4) for k, v in quota_total.items()}
            if quota_total and successes else {})
        success_rows = [r for r in rows if r.success]
        success_rate = successes / n if n else 0.0
        total_agent_ms = sum(r.agent_ms for r in rows)
        plan = next((r.plan for r in rows if r.plan), "")
        tier = "free" if plan == "free" else "paid"
        out.append({
            "model": model,
            "plan": plan,
            "tier": tier,
            "trials": n,
            "successes": successes,
            "success_rate": round(success_rate, 4),
            "first_try_successes": first_try_successes,
            "first_try_rate": round(first_try_successes / n, 4) if n else 0.0,
            "rejected": rejected,
            "failed": failed,
            "parked": parked,
            "timeout": timed_out,
            "errors": errors,
            "estimated_cost_usd": total_estimated,
            "avg_cost_usd": avg_cost,
            "cost_per_success_usd": cost_per_success,
            "recorded_cost_usd": recorded_total,
            "recorded_cost_per_success_usd": (
                round(recorded_total / successes, 6) if successes else None),
            "total_input_tokens": sum(r.input_tokens for r in rows),
            "total_output_tokens": sum(r.output_tokens for r in rows),
            "total_reasoning_tokens": sum(r.reasoning_tokens for r in rows),
            "total_cache_read_tokens": sum(r.cache_read_tokens for r in rows),
            "total_cache_write_tokens": sum(r.cache_write_tokens for r in rows),
            "avg_attempts": round(sum(r.attempts for r in rows) / n, 2) if n else 0.0,
            "avg_agent_ms": round(total_agent_ms / n) if n else 0,
            "avg_total_ms": round(sum(r.total_ms for r in rows) / n) if n else 0,
            "agent_ms_per_success": (
                round(total_agent_ms / successes) if successes else None),
            "avg_success_agent_ms": (
                round(sum(r.agent_ms for r in success_rows) / len(success_rows))
                if success_rows else None),
            "avg_success_total_ms": (
                round(sum(r.total_ms for r in success_rows) / len(success_rows))
                if success_rows else None),
            "quota_delta": quota_total,
            "quota_per_success": quota_per_success,
            "rate_known": bool(rows) and all(r.rate_known for r in rows),
        })

    paid = _score_group([r for r in out if r["tier"] == "paid"],
                        weights, rank_by, is_free=False)
    free = _score_group([r for r in out if r["tier"] == "free"],
                        free_weights_for(weights), rank_by, is_free=True)
    return paid + free


def _build_report(*, run_id: str, repo: str, repo_path: str, base_ref: str,
                  base_sha: str, started: str, finished: str, status: str,
                  trials: int, cases: Sequence[SuiteCase],
                  model_refs: Sequence[tuple[str, dict]],
                  results: Sequence[TrialResult],
                  weights: dict[str, float], rank_by: str,
                  keep_worktrees: bool, out_path: Path,
                  max_attempts: int = DEFAULT_MAX_ATTEMPTS,
                  max_cost_usd: float = 0.0,
                  stop_reason: str = "",
                  suite_name: str = "", suite_sha256: str = "") -> dict:
    summary = summarize_results(results, weights=weights, rank_by=rank_by)
    return {
        "id": run_id,
        "status": status,
        "stop_reason": stop_reason,
        "suite": suite_name,
        "suite_sha256": suite_sha256,
        "repo": repo,
        "repo_path": str(repo_path),
        "base_ref": base_ref,
        "base_sha": base_sha,
        "started": started,
        "finished": finished,
        "trials_per_task": int(trials),
        "max_attempts": int(max_attempts),
        "max_cost_usd": float(max_cost_usd or 0.0),
        "tasks": [c.id for c in cases],
        "cases": [
            {
                "id": c.id,
                "repo": c.repo,
                "task_id": c.task.id,
                "base_sha": c.base_sha,
                "category": c.category,
                "difficulty": c.difficulty,
            }
            for c in cases
        ],
        "models": [m for m, _ in model_refs],
        "results": [dataclasses.asdict(r) for r in results],
        "summary": summary,
        "paid_summary": [r for r in summary if r.get("tier") != "free"],
        "free_summary": [r for r in summary if r.get("tier") == "free"],
        "weights": weights,
        "free_weights": free_weights_for(weights),
        "rank_by": rank_by,
        "keep_worktrees": bool(keep_worktrees),
        "out_path": str(out_path),
    }


def _progress_line(case_no: int, total_cases: int, result: TrialResult) -> str:
    cost = _fmt_cost(result.estimated_cost_usd) if result.plan != "free" else "free"
    label = result.case_id or result.task_id
    return (
        f"[{case_no}/{total_cases}] {label} · {result.model} "
        f"(t{result.trial}) -> {result.status} "
        f"({result.attempts} att, {_fmt_ms(result.agent_ms)}, {cost})"
    )


def _resolve_repo_path(repo: str, override: Path | None,
                       reg_cache: list) -> Path:
    if override is not None:
        rpath = Path(override)
    else:
        if not reg_cache:
            reg_cache.append(registry.load())
        rpath = Path(reg_cache[0].path(repo))
    if not (rpath / ".git").exists():
        raise ValueError(f"{rpath} is not a git repository")
    return rpath


def run_benchmark(*, model_values: Sequence[str],
                  repo: str = "",
                  suite: str | Path | None = None,
                  task_ids: Sequence[str] = (), source: str = "",
                  limit: int = 0, trials: int = 1, base_ref: str = "",
                  repo_path: Path | None = None,
                  repo_paths: dict[str, Path] | None = None,
                  client=None,
                  run: Callable | None = None,
                  keep_worktrees: bool = False,
                  out_path: Path | None = None,
                  weights: dict | None = None,
                  rank_by: str = "overall",
                  max_attempts: int = DEFAULT_MAX_ATTEMPTS,
                  max_cost_usd: float | None = DEFAULT_MAX_COST_USD,
                  on_progress: Callable[[str], None] | None = None,
                  poll_interval_s: float = POLL_INTERVAL_S,
                  turn_timeout_s: float = TURN_TIMEOUT_S) -> dict:
    """Run the model comparison matrix and persist the JSON report.

    Either supply `suite` (a frozen suite name/path where each case pins its
    own repo, commit SHA, task, and brief) or `repo` (for an ad-hoc run against
    live queue tasks at a single `base_ref`).
    """
    if not model_values:
        raise ValueError("benchmark requires at least one model")
    if int(trials) < 1:
        raise ValueError("trials must be >= 1")
    if int(max_attempts) < 1:
        raise ValueError("max_attempts must be >= 1")
    cost_cap = 0.0 if max_cost_usd is None else float(max_cost_usd)
    if not math.isfinite(cost_cap) or cost_cap < 0:
        raise ValueError("max_cost_usd must be a finite non-negative number")
    if rank_by not in RANK_BYS:
        raise ValueError(f"rank_by must be one of {', '.join(RANK_BYS)}")
    if not suite and not repo:
        raise ValueError("benchmark requires either suite or repo")
    if suite and base_ref:
        raise ValueError(
            "cannot combine suite with base_ref (each suite case pins its own base_sha)")
    weights = normalize_weights(weights)
    reg_cache: list = []
    suite_name = ""
    suite_sha256 = ""
    resolved_cases: list[tuple[SuiteCase, Path]] = []
    if suite:
        meta, raw_cases, suite_sha256 = load_suite(suite)
        suite_name = meta["name"]
        selected = raw_cases
        if repo:
            selected = [c for c in selected if c.repo == repo]
        if task_ids:
            wanted = list(task_ids)
            by_key: dict[str, SuiteCase] = {}
            for c in selected:
                by_key[c.id] = c
                by_key[c.task.id] = c
            missing = [tid for tid in wanted if tid not in by_key]
            if missing:
                raise ValueError(
                    f"suite {suite_name!r}: no case(s): {', '.join(missing)}")
            selected = [by_key[tid] for tid in wanted]
        if source:
            selected = [c for c in selected if task_source(c.task) == source]
        if limit and int(limit) > 0:
            selected = selected[:int(limit)]
        if not selected:
            raise ValueError(f"suite {suite_name!r}: no matching cases")
        for c in selected:
            override = (repo_paths or {}).get(c.repo) or c.repo_path
            if override is None and repo_path is not None and len({x.repo for x in selected}) == 1:
                override = repo_path
            rpath = _resolve_repo_path(c.repo, override, reg_cache)
            sha = resolve_base(rpath, c.base_sha)
            resolved_cases.append((dataclasses.replace(c, base_sha=sha), rpath))
        unique_repos = sorted({c.repo for c, _ in resolved_cases})
        report_repo = unique_repos[0] if len(unique_repos) == 1 else "multi"
        report_repo_path = str(resolved_cases[0][1]) if len(unique_repos) == 1 else ""
        report_base_ref = ""
        report_base_sha = (
            resolved_cases[0][0].base_sha
            if len({c.base_sha for c, _ in resolved_cases}) == 1 and len(unique_repos) == 1
            else "")
    else:
        effective_ref = base_ref or "HEAD"
        rpath = _resolve_repo_path(repo, repo_path, reg_cache)
        tasks = select_tasks(repo, task_ids, source=source, limit=limit)
        base_sha = resolve_base(rpath, effective_ref)
        for t in tasks:
            resolved_cases.append((
                SuiteCase(id=t.id, repo=repo, base_sha=base_sha, task=t),
                rpath,
            ))
        report_repo = repo
        report_repo_path = str(rpath)
        report_base_ref = effective_ref
        report_base_sha = base_sha
    cases = [c for c, _ in resolved_cases]
    model_refs: list[tuple[str, dict]] = []
    seen_models: set[str] = set()
    for value in model_values:
        raw = str(value).strip()
        if not raw:
            continue
        ref = registry.parse_model(raw)
        key = registry.format_model(ref) or raw
        if key in seen_models:
            raise ValueError(f"duplicate model {key!r}")
        seen_models.add(key)
        model_refs.append((key, ref))
    if not model_refs:
        raise ValueError("benchmark requires at least one model")
    if client is None:
        try:
            import opencode_client
            client = opencode_client.Client(opencode_client.discover())
        except Exception as exc:                           # noqa: BLE001
            raise RuntimeError(f"OpenCode service unavailable: {exc}") from exc
    run = run or run_gradle
    ref_prices, _meta = pricing.reference_catalog()
    live_prices = pricing.live_prices(client)
    run_id = "bench-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    run_dir = Path(BENCH_DIR) / run_id
    work_root = run_dir / "worktrees"
    patch_root = run_dir / "patches"
    run_dir.mkdir(parents=True, exist_ok=True)
    if out_path is None:
        out_path = run_dir / "result.json"
    else:
        out_path = Path(out_path)
    started = store.utc_stamp()
    results: list[TrialResult] = []
    total_cases = int(trials) * len(resolved_cases) * len(model_refs)
    case_no = 0
    total_spend = 0.0
    stop_reason = ""
    lock_path = run_dir / ".lock"
    with lock_path.open("a+b") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            appstate.write_json(out_path, _build_report(
                run_id=run_id, repo=report_repo, repo_path=report_repo_path,
                base_ref=report_base_ref, base_sha=report_base_sha,
                started=started, finished="", status="running",
                trials=trials, cases=cases, model_refs=model_refs,
                results=results, weights=weights, rank_by=rank_by,
                keep_worktrees=keep_worktrees, out_path=out_path,
                max_attempts=int(max_attempts), max_cost_usd=cost_cap,
                stop_reason=stop_reason,
                suite_name=suite_name, suite_sha256=suite_sha256))
            prune_orphan_worktrees(
                [rpath for _, rpath in resolved_cases], bench_dir=BENCH_DIR)
            work_root.mkdir(parents=True, exist_ok=True)
            for trial in range(1, int(trials) + 1):
                if stop_reason:
                    break
                for case, case_repo_path in resolved_cases:
                    if stop_reason:
                        break
                    for model_key, model_ref in model_refs:
                        if cost_cap > 0 and total_spend >= cost_cap:
                            stop_reason = (
                                f"spend ${_fmt_cost(total_spend).lstrip('$')} "
                                f"reached max-cost cap ${_fmt_cost(cost_cap).lstrip('$')}"
                            )
                            if on_progress is not None:
                                on_progress(f"stopped early: {stop_reason}")
                            break
                        case_no += 1
                        slug = (
                            f"{case_no:03d}-{_safe(case.id)[-30:]}-"
                            f"{_safe(model_key)[-30:]}-t{trial}")
                        dest = work_root / slug
                        patch_file = patch_root / f"{slug}.patch"
                        make_worktree(case_repo_path, dest, case.base_sha)
                        try:
                            result = run_trial(
                                client, repo=case.repo, task=case.task,
                                model_key=model_key, model_ref=model_ref,
                                worktree=dest, run=run,
                                ref_prices=ref_prices, live_prices=live_prices,
                                run_id=run_id, trial=trial, base_sha=case.base_sha,
                                patch_path=patch_file,
                                brief_template=case.brief_template,
                                case_id=case.id,
                                max_attempts=int(max_attempts),
                                poll_interval_s=poll_interval_s,
                                turn_timeout_s=turn_timeout_s)
                        except Exception as exc:                   # noqa: BLE001
                            price = pricing.rates_for(model_key, ref_prices, live_prices)
                            rates = price["rates"] if isinstance(price, dict) else None
                            result = TrialResult(
                                run_id=run_id, model=model_key,
                                plan=pricing.plan_for(model_key, rates),
                                task_id=case.task.id,
                                task_source=task_source(case.task),
                                trial=trial, status="error", success=False,
                                attempts=0,
                                note=f"{type(exc).__name__}: {exc}"[:300],
                                session_id="", agent_ms=0, total_ms=0,
                                input_tokens=0, output_tokens=0, reasoning_tokens=0,
                                cache_read_tokens=0, cache_write_tokens=0,
                                recorded_cost_usd=0.0, estimated_cost_usd=None,
                                rate_known=rates is not None, proof_ok=None,
                                gate_ok=None, files_changed=(), quota_before={},
                                quota_after={}, quota_delta={},
                                repo=case.repo, base_sha=case.base_sha,
                                case_id=case.id)
                        finally:
                            if not keep_worktrees:
                                remove_worktree(case_repo_path, dest)
                        results.append(result)
                        total_spend += _trial_spend_usd(result)
                        if result.status == "error" and model_pool.is_billing_error(result.note):
                            stop_reason = f"provider billing error: {result.note[:140]}"
                        appstate.write_json(out_path, _build_report(
                            run_id=run_id, repo=report_repo, repo_path=report_repo_path,
                            base_ref=report_base_ref, base_sha=report_base_sha,
                            started=started, finished="", status="running",
                            trials=trials, cases=cases, model_refs=model_refs,
                            results=results, weights=weights, rank_by=rank_by,
                            keep_worktrees=keep_worktrees, out_path=out_path,
                            max_attempts=int(max_attempts), max_cost_usd=cost_cap,
                            stop_reason=stop_reason,
                            suite_name=suite_name, suite_sha256=suite_sha256))
                        if on_progress is not None:
                            on_progress(_progress_line(case_no, total_cases, result))
                        if stop_reason:
                            if on_progress is not None:
                                on_progress(f"stopped early: {stop_reason}")
                            break
            if not keep_worktrees:
                try:
                    work_root.rmdir()
                except OSError:
                    pass
            report = _build_report(
                run_id=run_id, repo=report_repo, repo_path=report_repo_path,
                base_ref=report_base_ref, base_sha=report_base_sha, started=started,
                finished=store.utc_stamp(),
                status="stopped" if stop_reason else "completed",
                trials=trials, cases=cases,
                model_refs=model_refs, results=results, weights=weights,
                rank_by=rank_by, keep_worktrees=keep_worktrees, out_path=out_path,
                max_attempts=int(max_attempts), max_cost_usd=cost_cap,
                stop_reason=stop_reason,
                suite_name=suite_name, suite_sha256=suite_sha256)
            appstate.write_json(out_path, report)
            return report
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _fmt_cost(value: float | None) -> str:
    if value is None:
        return "—"
    if value == 0:
        return "$0.00"
    if value < 0.01:
        return f"${value:.4f}"
    if value < 1:
        return f"${value:.3f}"
    return f"${value:.2f}"


def _fmt_ms(value: int | None) -> str:
    return "—" if value is None else f"{value / 1000:.1f}s"


def _fmt_weights(weights: dict, *, include_cost: bool = True) -> str:
    parts = []
    if include_cost:
        parts.append(f"cost {weights.get('cost', 0) * 100:.0f}%")
    parts.append(f"correctness {weights.get('correctness', 0) * 100:.0f}%")
    parts.append(f"speed {weights.get('speed', 0) * 100:.0f}%")
    return " / ".join(parts)


def _format_paid_table(rows: list[dict], rank_by: str,
                       weights: dict) -> list[str]:
    lines = [
        f"Paid models — ranked by {rank_by} "
        f"(weights: {_fmt_weights(weights, include_cost=True)})",
        f"{'#':>2} {'Model':<40} {'Plan':<12} {'OK':>6} {'Rej':>4} {'Fail':>5} "
        f"{'Cost/OK':>10} {'Cost':>5} {'Corr':>5} {'Speed':>5} {'Overall':>7} "
        f"{'Quota/OK r/w/m':>18} {'Agent/OK':>9}",
    ]
    for index, row in enumerate(rows, 1):
        ok = f"{row['successes']}/{row['trials']}"
        q = row.get("quota_per_success") or {}
        quota_text = (
            f"{q.get('rolling', 0):.1f}/{q.get('weekly', 0):.1f}/"
            f"{q.get('monthly', 0):.1f}" if q else "—")
        fail = row["failed"] + row["parked"] + row["timeout"] + row["errors"]
        rank = row.get("rank", index)
        agent_ok = row.get("agent_ms_per_success")
        if agent_ok is None:
            agent_ok = row.get("avg_success_agent_ms")
        lines.append(
            f"{rank:>2} {row['model']:<40} {row['plan']:<12} {ok:>6} "
            f"{row['rejected']:>4} {fail:>5} "
            f"{_fmt_cost(row['cost_per_success_usd']):>10} "
            f"{row.get('cost_score', 0):>5.1f} "
            f"{row.get('correctness_score', 0):>5.1f} "
            f"{row.get('speed_score', 0):>5.1f} "
            f"{row.get('overall_score', 0):>7.1f} "
            f"{quota_text:>18} {_fmt_ms(agent_ok):>9}")
    return lines


def _format_free_table(rows: list[dict], rank_by: str,
                       weights: dict) -> list[str]:
    effective_rank = "overall" if rank_by == "cost" else rank_by
    lines = [
        f"Free models — ranked by {effective_rank} "
        f"(weights: {_fmt_weights(weights, include_cost=False)})",
        f"{'#':>2} {'Model':<40} {'OK':>6} {'Rej':>4} {'Fail':>5} "
        f"{'Corr':>5} {'Speed':>5} {'Overall':>7} {'Agent/OK':>9}",
    ]
    for index, row in enumerate(rows, 1):
        ok = f"{row['successes']}/{row['trials']}"
        fail = row["failed"] + row["parked"] + row["timeout"] + row["errors"]
        rank = row.get("rank", index)
        agent_ok = row.get("agent_ms_per_success")
        if agent_ok is None:
            agent_ok = row.get("avg_success_agent_ms")
        lines.append(
            f"{rank:>2} {row['model']:<40} {ok:>6} "
            f"{row['rejected']:>4} {fail:>5} "
            f"{row.get('correctness_score', 0):>5.1f} "
            f"{row.get('speed_score', 0):>5.1f} "
            f"{row.get('overall_score', 0):>7.1f} "
            f"{_fmt_ms(agent_ok):>9}")
    return lines


def _short_cell(rows: list[dict]) -> str:
    if not rows:
        return "—"
    if len(rows) == 1:
        r = rows[0]
        st = r.get("status", "")
        att = r.get("attempts", 0)
        if st == "done":
            return f"OK({att})"
        tag = {
            "failed": "FAIL",
            "rejected": "REJ",
            "parked": "PARK",
            "timeout": "TO",
            "error": "ERR",
        }.get(st, st[:4].upper() or "?")
        return tag
    ok = sum(1 for r in rows if r.get("success"))
    return f"{ok}/{len(rows)}"


def _format_task_matrix(tasks: list[str], models: list[str],
                        results: list[dict]) -> list[str]:
    if not tasks or not models or not results:
        return []
    by_pair: dict[tuple[str, str], list[dict]] = {}
    for r in results:
        cid = str(r.get("case_id") or r.get("task_id") or "")
        key = (cid, str(r.get("model", "")))
        by_pair.setdefault(key, []).append(r)
    short = [m.split("/", 1)[-1] for m in models]
    labels = [
        (m if short.count(s) > 1 else s)[-28:]
        for m, s in zip(models, short)
    ]
    task_w = max(4, min(32, max(len(t) for t in tasks)))
    col_w = max(8, max(len(lbl) for lbl in labels))
    header = f"{'Task':<{task_w}} " + " ".join(f"{lbl:>{col_w}}" for lbl in labels)
    lines = ["Tasks", header]
    for tid in tasks:
        cells = [_short_cell(by_pair.get((tid, m), [])) for m in models]
        lines.append(
            f"{tid[:task_w]:<{task_w}} "
            + " ".join(f"{c:>{col_w}}" for c in cells))
    return lines


def format_report(report: dict) -> str:
    tasks = report.get("tasks") or []
    models = report.get("models") or []
    rank_by = report.get("rank_by") or "overall"
    weights = report.get("weights") or DEFAULT_WEIGHTS
    free_weights = report.get("free_weights") or free_weights_for(weights)
    summary = report.get("summary") or []
    if "paid_summary" in report or "free_summary" in report:
        paid = report.get("paid_summary") or []
        free = report.get("free_summary") or []
    else:
        paid = [r for r in summary
                if r.get("tier") != "free" and r.get("plan") != "free"]
        free = [r for r in summary
                if r.get("tier") == "free" or r.get("plan") == "free"]
    suite_name = report.get("suite") or ""
    if suite_name:
        sha8 = str(report.get("suite_sha256") or "")[:8]
        target = f"suite {suite_name}" + (f" ({sha8})" if sha8 else "")
        unit = "case(s)"
    else:
        target = (f"{report.get('repo', '')} @ "
                  f"{str(report.get('base_sha', ''))[:8]}")
        unit = "task(s)"
    lines = [
        f"Benchmark {report.get('id', '')}: {target} · {len(tasks)} {unit} × "
        f"{report.get('trials_per_task', 1)} trial(s) · {len(models)} model(s)",
    ]
    if report.get("stop_reason"):
        lines.append(f"NOTE: stopped early — {report['stop_reason']}")
    if paid:
        lines.append("")
        lines.extend(_format_paid_table(paid, rank_by, weights))
    if free:
        lines.append("")
        lines.extend(_format_free_table(free, rank_by, free_weights))
    if not paid and not free:
        lines.append("")
        lines.append("No results recorded.")
    ordered_models = [r["model"] for r in paid] + [r["model"] for r in free]
    matrix = _format_task_matrix(
        tasks, ordered_models or models, report.get("results") or [])
    if matrix:
        lines.append("")
        lines.extend(matrix)
    lines.append("")
    lines.append(
        "Paid and free models are scored and ranked separately (free models "
        "use correctness and speed only). Cost/OK and Agent/OK divide total "
        "estimated list-price cost and total agent time across all trials by "
        "successes, so failed and rejected attempts count against both. "
        "Cost/Corr/Speed are 0–100 scores relative to the best model in the "
        "same tier. Quota/OK is the OpenCode Go percent-point delta per "
        "success (rolling/weekly/monthly), recorded for opencode-go models "
        "only.")
    return "\n".join(lines)
