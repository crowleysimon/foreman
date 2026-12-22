"""Repair sessions: one agent fixes a failed landing on foreman/work.

Handles merge conflicts plus Tier 2 (`gate`), Tier 3 (`emulator` contract
checker), and Tier 4 (`review` blocker) failures. Commits its repair on
`foreman/work` without rewriting history so the next landing pass re-verifies
the updated branch tip.
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

import appstate
from opencode_client import ServiceError, ServiceUnavailable, idle_state
from runner import ensure_worktree, repo_scope
import usage

REPAIR_DIR: Path = appstate.data_path("repairs")
STATUSES = ("running", "parked", "done", "failed")
WORK = "foreman/work"

REPAIR_PERMISSIONS = appstate.coding_permissions(appstate.guidelines_path().parent)


@dataclass(frozen=True)
class Repair:
    id: str
    repo: str
    session_id: str
    status: str          # running | parked | done | failed
    note: str
    question: dict | None
    started: str
    landing: str         # the failed landing record this repair answers
    lineage_id: str = ""


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _path(rid: str) -> Path:
    return REPAIR_DIR / f"{rid}.json"


def new_id(repo: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{repo}-{stamp}"


def save(r: Repair) -> None:
    appstate.write_json(_path(r.id), dataclasses.asdict(r))


def load(rid: str) -> Repair:
    raw = appstate.read_json(_path(rid), None, want=dict)
    if raw is None:
        raise ValueError(f"{_path(rid)}: no such repair")
    raw.setdefault("lineage_id", "")
    try:
        return Repair(**raw)
    except TypeError as exc:
        raise ValueError(f"{_path(rid)}: malformed repair ({exc})") from exc


def list_repairs() -> list[str]:
    if not REPAIR_DIR.is_dir():
        return []
    return sorted(p.stem for p in REPAIR_DIR.glob("[!.]*.json"))


def load_all() -> tuple[list[Repair], list[str]]:
    good: list[Repair] = []
    bad: list[str] = []
    for rid in list_repairs():
        try:
            good.append(load(rid))
        except (ValueError, OSError):
            bad.append(rid)
    return good, bad


def active_for(repo: str) -> Repair | None:
    for r in load_all()[0]:
        if r.repo == repo and r.status in ("running", "parked"):
            return r
    return None


def latest_for(repo: str) -> Repair | None:
    for rid in reversed(list_repairs()):
        try:
            r = load(rid)
        except ValueError:
            continue
        if r.repo == repo:
            return r
    return None


def latest_by_repo() -> dict[str, Repair]:
    """Newest repair per repo, loading each record at most once."""
    out: dict[str, Repair] = {}
    for rid in reversed(list_repairs()):
        try:
            r = load(rid)
        except (ValueError, OSError):
            continue
        out.setdefault(r.repo, r)
    return out


def replace_and_save(r: Repair, **fields) -> Repair:
    out = replace(r, **fields)
    save(out)
    return out


def repairable(record) -> bool:
    """Whether an agent can act on this failed landing."""
    if record.status != "failed":
        return False
    tier = getattr(record, "tier", "")
    if tier in ("gate", "slop", "emulator", "review", "merge"):
        return True
    return (record.note.startswith("gate:")
            or record.note.startswith("slop:")
            or record.note.startswith("merge conflict"))


def _failing_lines(gate: dict) -> list[str]:
    runs = gate.get("runs") or []
    if not runs:
        return []
    stdout = str((runs[-1] or {}).get("stdout", ""))
    out = []
    for line in stdout.splitlines():
        text = line.strip()
        if " FAILED" in text and not text.startswith(">"):
            out.append(text)
    return out


def repair_brief(repo: str, app_path: Path, record) -> str:
    gate = record.gate or {}
    runs = gate.get("runs") or []
    tier = getattr(record, "tier", "")
    findings = getattr(record, "findings", ()) or ()
    bundle = getattr(record, "bundle", "") or ""
    detail = ""

    if tier == "merge" or record.note.startswith("merge conflict"):
        detail = (f"The landing's merge of {WORK} into {record.base} "
                  f"conflicted.\n"
                  f"Resolve it by merging {record.base} into {WORK}, "
                  f"resolving the\n"
                  f"conflicts, and committing the merge. Then stop.\n")
    elif tier == "slop":
        lines = [
            f"  - [{f.get('rule_id', 'slop')}] {f.get('file', '(repo)')}"
            + (f":{f.get('line')}" if f.get("line") else "")
            + f": {f.get('summary', '')}"
            for f in findings if isinstance(f, dict)
        ]
        findings_block = "\n".join(lines) or f"  - {record.note}"
        detail = (
            f"Tier 2 Deterministic Anti-Slop Static Check failed:\n{findings_block}\n"
        )
    elif tier == "emulator":
        lines = [
            f"  - [{f.get('rule_id', '?')}] {f.get('shot', '')}: measured={f.get('measured', '')} (expected: {f.get('expected', '')})"
            for f in findings if isinstance(f, dict)
        ]
        bundle_info = ""
        if bundle:
            bdir = appstate.RUNS_DIR / bundle
            bundle_info = f"\nEmulator bundle evidence directory: {bdir} (inspect shots/, xml/, notes.json, logcat.txt)\n"
            has_crash = any(isinstance(f, dict) and f.get("rule_id") == "no-crash-or-anr" for f in findings)
            logcat_path = bdir / "logcat.txt"
            if has_crash and logcat_path.is_file():
                try:
                    tail = "\n".join(logcat_path.read_text(encoding="utf-8", errors="replace").splitlines()[-40:])
                    if tail.strip():
                        bundle_info += f"\nlogcat.txt tail:\n{tail}\n"
                except OSError:
                    pass
        findings_block = "\n".join(lines) or f"  - {record.note}"
        detail = (
            f"Tier 3 TT9 Emulator Contract Gate failed:\n{findings_block}"
            f"{bundle_info}\n"
        )
    elif tier == "review":
        blocker_items = [
            f for f in findings
            if isinstance(f, dict) and f.get("severity", "blocker") == "blocker"
        ]
        chosen = blocker_items or [f for f in findings if isinstance(f, dict)]
        lines = [
            f"  - [{f.get('severity', 'blocker')}] {f.get('file', '(repo)')}: {f.get('summary', '')}"
            for f in chosen
        ]
        findings_block = "\n".join(lines) or f"  - {record.note}"
        detail = f"Tier 4 Independent Adversarial Review flagged blocker(s):\n{findings_block}\n"
    elif runs:
        run = runs[-1]
        fails = _failing_lines(gate)
        fail_lines = ("\nFailing test(s) from the run:\n"
                      + "\n".join(f"  - {ln}" for ln in fails)) if fails else ""
        detail = (f"The gate failed on {run.get('command', '')} "
                  f"(exit {run.get('exit_code', '?')}). Output tail:\n"
                  f"{run.get('stdout', '')}{fail_lines}\n")

    n = len(record.commits or ())
    scope = repo_scope(repo)
    return f"""You are repairing a failed landing in the {repo} Android app.

The repository root is: {app_path}
The branch to fix is {WORK}; {n} commit(s) on it are waiting to land on
{record.base}. Work only inside {app_path}. Commit your fix on {WORK};
never commit on {record.base}; do not rebase or amend existing commits.

The landing failed. Its record says: {record.note}

{detail}
Rules, all binding:
* If a decision is genuinely the human's, ask it with the `question` tool.
  The repair parks until they answer and other work keeps running.
* Investigate before changing anything; the failure's own output above is
  the evidence.
* A gate failure is usually a test another change moved out from under it.
  Update the test only when the new behaviour is the intended one; never
  weaken an assertion just to make it pass.
* Make the smallest change that resolves the failure, and write/update a unit
  or flow test covering your fix.
* You may run the relevant test(s) to check your fix. The full landing gate
  re-runs automatically after you commit on {WORK}.
* Commit the fix on {WORK} using a clean Conventional Commit subject
  (`<type>(<scope>): <summary>` or `<type>: <summary>`, <=80 chars):
  - Use `<type>` from `fix`, `test`, `refactor`, `feat`, `docs`, `chore`.
  - Use `<scope>` for the feature, screen, or component changed (e.g.
    `radar`, `locations`, `tests`); never use the repo/app name (`{repo}`
    or `{scope}`) as the scope.
  - Write `<summary>` in plain, concise, imperative English describing the
    outcome; avoid internal symbol names or test mechanics.
  - Never include raw `proposal:<hash>`, task IDs, or internal session IDs
    (`ses_...`) in the commit subject. Do not amend.
* If nothing needs fixing, make no change and say so.
* When you are done, stop.
"""


def start(repo: str, app_path: Path, record, client, model,
          permissions=None) -> Repair:
    wt = ensure_worktree(repo, Path(app_path),
                         base_branch=getattr(record, "base", "") or "")
    extra_dirs: tuple[Path, ...] = ()
    bundle = getattr(record, "bundle", "") or ""
    if getattr(record, "tier", "") == "emulator" and bundle:
        extra_dirs = (appstate.RUNS_DIR / bundle,)
    effective_perms = (
        appstate.coding_permissions(wt, extra_dirs=extra_dirs)
        if permissions is None or permissions is REPAIR_PERMISSIONS
        else permissions
    )
    r = Repair(id=new_id(repo), repo=repo, session_id="", status="running",
               note="", question=None, started=_stamp(), landing=record.id,
               lineage_id=getattr(record, "lineage_id", ""))
    sid = client.create_session(wt, f"foreman: repair {repo}",
                                model=model, permissions=effective_perms)
    r = replace(r, session_id=sid)
    save(r)
    try:
        client.prompt(sid, repair_brief(repo, wt, record))
    except (ServiceError, ServiceUnavailable) as exc:
        return replace_and_save(r, status="failed",
                                note=f"prompt failed: {exc}"[:300])
    return r


def poll(r: Repair, client) -> Repair:
    import session_runner
    res = session_runner.poll_session(client, r.session_id)
    if res.state == "paused":
        return r
    if res.state == "parked":
        if r.status != "parked" or r.question != res.park_snapshot:
            return replace_and_save(r, status="parked", question=res.park_snapshot)
        return r
    if res.state == "running":
        if r.status != "running":
            return replace_and_save(r, status="running", question=None)
        return r
    if res.state == "failed" and not res.outcome:
        return replace_and_save(r, status="failed", note=res.error_note)
    usage.record_from_client(client, r.session_id, role="repair", repo=r.repo,
                             extra={"landing": r.landing,
                                    "outcome": res.outcome})
    if res.state == "failed":
        return replace_and_save(r, status="failed", question=None,
                                note=res.error_note)
    return replace_and_save(r, status="done", question=None,
                            note="session finished")
