"""Run one fix task, under preconditions, and return its proof.

This is the only module in foreman that executes commands or writes to a git
repo. Everything else is pure or writes foreman's own state.

Constraint 11 is the shape of the module: every precondition is a Refusal
raised BEFORE the first command runs. A worker that fails a precondition has
touched nothing.
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import appstate
from proof import MutationCheck, Proof, Step
from sweepbridge import RepoLock


PROTECTED_BRANCHES = ("main", "master")
WORK_BRANCH = "foreman/work"

_REPO_SCOPE_MAP = {
    "settings": "panel",
    "sudoku": "games",
}
_PROPOSAL_PREFIX_RE = re.compile(
    r"^(?:[A-Za-z0-9._-]+:)?proposal:[A-Za-z0-9._-]+(?:\s*[:\-—]\s*|\s+)?",
    re.IGNORECASE,
)
_CC_PREFIX_RE = re.compile(
    r"^(feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert)"
    r"(?:\(([^)]+)\))?:\s*(.+)$",
    re.IGNORECASE,
)
_SUBSYSTEM_PREFIX_RE = re.compile(r"^([A-Za-z][A-Za-z0-9-]{1,15}):\s+(.+)$")
_NON_SCOPE_PREFIXES = frozenset({
    "add", "allow", "bug", "chore", "clamp", "docs", "enable", "error",
    "feat", "fix", "implement", "introduce", "issue", "keep", "make", "note",
    "preserve", "refactor", "remove", "restore", "support", "test", "tests",
    "todo", "update", "warning",
})
MAX_COMMIT_SUBJECT_LEN = 80


def repo_scope(repo: str) -> str:
    """Map an internal Foreman repo key to its legacy repo-level scope."""
    key = " ".join(str(repo or "").split()).lower()
    return _REPO_SCOPE_MAP.get(key, key or "app")


def _banned_repo_scopes(repo: str) -> set[str]:
    key = " ".join(str(repo or "").split()).lower()
    scopes = {repo_scope(repo)}
    if key:
        scopes.add(key)
    return scopes


def _clean_scope(raw: str, banned: set[str]) -> str:
    scope = re.sub(r"[^a-z0-9_-]+", "-", " ".join(str(raw or "").split()).lower()).strip("-_")
    if not scope or scope in banned:
        return ""
    return scope


def _infer_commit_type(summary: str) -> str:
    low = summary.lower()
    if low.startswith(("add test", "update test", "fix test", "test ", "tests ")):
        return "test"
    if low.startswith(("refactor ", "clean up ", "cleanup ")):
        return "refactor"
    if low.startswith(("document ", "docs ")):
        return "docs"
    if low.startswith(("add ", "implement ", "support ", "introduce ", "allow ", "enable ")):
        return "feat"
    return "fix"


def format_commit_message(
    repo: str,
    task_id: str,
    title: str = "",
    *,
    commit_type: str = "",
    scope: str = "",
) -> str:
    """Build a Conventional Commit message with a `Foreman-Task:` body trailer.

    Keeps meaningful component/subsystem scopes while stripping redundant
    repository names, and caps the subject line at 80 characters.
    """
    banned = _banned_repo_scopes(repo)
    tid = " ".join(str(task_id or "").split())

    cleaned = " ".join(str(title or "").split())
    if cleaned:
        cleaned = _PROPOSAL_PREFIX_RE.sub("", cleaned).strip(" :-—")
        cleaned = " ".join(cleaned.split())

    parsed_type = ""
    parsed_scope = ""
    if cleaned:
        cc_match = _CC_PREFIX_RE.match(cleaned)
        if cc_match:
            parsed_type = cc_match.group(1).lower()
            parsed_scope = _clean_scope(cc_match.group(2) or "", banned)
            cleaned = cc_match.group(3).strip()
        else:
            sub_match = _SUBSYSTEM_PREFIX_RE.match(cleaned)
            if sub_match:
                cand_scope = sub_match.group(1).lower()
                if cand_scope not in _NON_SCOPE_PREFIXES and cand_scope not in banned:
                    parsed_scope = _clean_scope(cand_scope, banned)
                    cleaned = sub_match.group(2).strip()

    if cleaned:
        summary = cleaned
    elif ":proposal:" in tid.lower() or tid.lower().startswith("proposal:"):
        summary = "apply verified fix"
    elif tid:
        summary = tid
    else:
        summary = "apply verified fix"

    ctype = " ".join(str(commit_type or "").split()).lower() or parsed_type or _infer_commit_type(summary)
    cscope = _clean_scope(scope, banned) or parsed_scope
    prefix = f"{ctype}({cscope}): " if cscope else f"{ctype}: "

    if len(prefix) + len(summary) > MAX_COMMIT_SUBJECT_LEN:
        avail = MAX_COMMIT_SUBJECT_LEN - len(prefix)
        if avail <= 3:
            summary = summary[:max(0, avail)]
        else:
            cut = summary[:avail - 3].rstrip()
            if " " in cut and len(cut.rsplit(" ", 1)[0]) >= avail // 2:
                cut = cut.rsplit(" ", 1)[0]
            summary = cut.rstrip(" ,;:-.") + "..."
            if len(prefix) + len(summary) > MAX_COMMIT_SUBJECT_LEN:
                summary = summary[:avail - 3] + "..."

    subject = f"{prefix}{summary}"
    if tid:
        return f"{subject}\n\nForeman-Task: {tid}"
    return subject

# Every step the prover and the gate run gets a hard ceiling. The 12-hour
# incident: `./gradlew :app:testDebugUnitTest` hung with an idle worker, the
# gate had no timeout, and the prover thread blocked all night. Thirty minutes
# is longer than any honest debug run and short enough that a hang reaches a
# verdict, not an operator with `kill`. Env-overridable for tests and ops.
STEP_TIMEOUT_S = 1800
GIT_TIMEOUT_S = 120


def step_timeout() -> int:
    """The step ceiling in seconds: the constant, or FOREMAN_STEP_TIMEOUT.

    A missing, non-numeric or non-positive value falls back to the default:
    an operator typo must not silently remove the only guard against the hang
    this exists to stop.
    """
    try:
        seconds = int(os.environ.get("FOREMAN_STEP_TIMEOUT", ""))
    except ValueError:
        return STEP_TIMEOUT_S
    return seconds if seconds > 0 else STEP_TIMEOUT_S


class Refusal(Exception):
    """A precondition said no. Nothing has been touched."""


class AlreadyFixed(Exception):
    """The agent reports the defect is already gone.

    Distinct from a no-op: a no-op means the run failed to produce anything,
    which is a failure. This means the task should never have been dispatched,
    which is a rejection -- and the queue's vocabulary already has that word.
    """


@dataclass(frozen=True)
class Preconditions:
    clean_tree: bool
    branch: str
    repo_path: Path


def _git_run(repo_path: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo_path), *args],
        capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
    )


def worktree_path(repo: str) -> Path:
    """Return the managed worktree directory for `repo` under `appstate.data_dir()`."""
    base = appstate.data_path("worktrees")
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(repo or "").strip()).strip("._") or "repo"
    cand = base / safe
    if cand.resolve().parent != base.resolve():
        raise Refusal(f"invalid worktree repo name: {repo!r}")
    return cand


def _git_common_dir(repo_path: Path) -> Path | None:
    res = _git_run(repo_path, "rev-parse", "--git-common-dir")
    if res.returncode != 0:
        return None
    raw = res.stdout.strip()
    if not raw:
        return None
    return (Path(repo_path) / raw).resolve()


def is_linked_worktree(wt: Path, repo_path: Path) -> bool:
    """Whether `wt` is a live git worktree sharing `repo_path`'s common git dir."""
    wt = Path(wt)
    repo_path = Path(repo_path)
    if not wt.is_dir() or not (wt / ".git").exists() or not (repo_path / ".git").exists():
        return False
    wt_common = _git_common_dir(wt)
    repo_common = _git_common_dir(repo_path)
    if wt_common is None or repo_common is None or wt_common != repo_common:
        return False
    return _git_run(wt, "status", "--porcelain").returncode == 0


def _copy_local_properties(source: Path, dest: Path) -> None:
    """Copy gitignored `local.properties` so Gradle finds Android SDK in the worktree."""
    local_props = Path(source) / "local.properties"
    dest_props = Path(dest) / "local.properties"
    if (local_props.is_file() and not dest_props.exists()
            and _git_run(source, "check-ignore", "-q", "local.properties").returncode == 0):
        shutil.copy2(local_props, dest_props)


def _work_branch_checked_out_at(repo_path: Path) -> Path | None:
    res = _git_run(repo_path, "worktree", "list", "--porcelain")
    if res.returncode != 0:
        return None
    cur_wt: Path | None = None
    want_ref = f"refs/heads/{WORK_BRANCH}"
    for line in res.stdout.splitlines():
        if line.startswith("worktree "):
            cur_wt = Path(line[len("worktree "):].strip())
        elif line.startswith("branch ") and line[len("branch "):].strip() == want_ref:
            return cur_wt.resolve() if cur_wt is not None else None
        elif not line.strip():
            cur_wt = None
    return None


def _resolve_base_branch(repo_path: Path, base_branch: str = "") -> str:
    candidates = [base_branch] if base_branch else []
    for name in PROTECTED_BRANCHES:
        if name not in candidates:
            candidates.append(name)
    for name in candidates:
        if _git_run(repo_path, "rev-parse", "--verify", "--quiet",
                    f"refs/heads/{name}").returncode == 0:
            return name
    return ""


def prune_worktrees(repo_path: Path) -> None:
    """Prune stale git worktree metadata refs for `repo_path`."""
    repo_path = Path(repo_path)
    if (repo_path / ".git").exists():
        _git_run(repo_path, "worktree", "prune")


def cleanup_worktree(repo: str, repo_path: Path) -> None:
    """Remove the managed worktree for `repo` and prune stale worktree refs."""
    repo_path = Path(repo_path)
    wt = worktree_path(repo)
    if wt.exists() and (repo_path / ".git").exists():
        res = _git_run(repo_path, "worktree", "remove", "--force", str(wt))
        if res.returncode != 0 and wt.exists():
            shutil.rmtree(wt, ignore_errors=True)
    elif wt.exists():
        shutil.rmtree(wt, ignore_errors=True)
    prune_worktrees(repo_path)


def ensure_worktree(repo: str, repo_path: Path, base_branch: str = "") -> Path:
    """Create or reuse the managed worktree on `WORK_BRANCH` for `repo`.

    Keeps the primary checkout untouched on its base branch. A clean legacy
    primary checkout currently sitting on `foreman/work` is switched back to
    `base_branch` (or `main`/`master`) first; a dirty one raises `Refusal`.
    """
    repo_path = Path(repo_path)
    if not (repo_path / ".git").exists():
        raise Refusal(f"{repo_path} is not a git repository")
    head_check = _git_run(repo_path, "rev-parse", "--verify", "HEAD")
    if head_check.returncode != 0:
        raise Refusal(f"git rev-parse failed for {repo}: {head_check.stderr.strip()}")

    wt = worktree_path(repo)
    if is_linked_worktree(wt, repo_path):
        br = _git_run(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if br == WORK_BRANCH:
            _copy_local_properties(repo_path, wt)
            return wt

    if wt.exists():
        _git_run(repo_path, "worktree", "remove", "--force", str(wt))
        if wt.exists():
            shutil.rmtree(wt, ignore_errors=True)
    prune_worktrees(repo_path)

    checked_out_at = _work_branch_checked_out_at(repo_path)
    if checked_out_at is not None:
        if checked_out_at == repo_path.resolve():
            st = _git_run(repo_path, "status", "--porcelain")
            if st.returncode != 0:
                raise Refusal(f"git status failed for {repo}: {st.stderr.strip()}")
            if st.stdout.strip():
                raise Refusal(
                    f"{repo}: {WORK_BRANCH} is checked out with uncommitted "
                    f"changes in {repo_path}; commit or stash before running "
                    f"in a worktree ({len(st.stdout.strip().splitlines())} change(s))"
                )
            target_base = _resolve_base_branch(repo_path, base_branch)
            if not target_base:
                raise Refusal(
                    f"{repo}: cannot move {repo_path} off {WORK_BRANCH} "
                    f"(no base branch found)"
                )
            co = _git_run(repo_path, "checkout", "-q", target_base)
            if co.returncode != 0:
                raise Refusal(
                    f"{repo}: failed to switch {repo_path} to {target_base}: "
                    f"{(co.stderr or co.stdout).strip()}"
                )
            print(f"foreman: {repo_path.name} moved off {WORK_BRANCH!r} onto {target_base!r}")
        elif not checked_out_at.exists():
            prune_worktrees(repo_path)
        elif checked_out_at != wt.resolve():
            raise Refusal(
                f"{repo}: {WORK_BRANCH} is already checked out at {checked_out_at}"
            )

    wt.parent.mkdir(parents=True, exist_ok=True)
    have_branch = _git_run(
        repo_path, "rev-parse", "--verify", "--quiet", f"refs/heads/{WORK_BRANCH}"
    ).returncode == 0
    if have_branch:
        add = _git_run(repo_path, "worktree", "add", str(wt), WORK_BRANCH)
    else:
        start_ref = _resolve_base_branch(repo_path, base_branch) or "HEAD"
        add = _git_run(repo_path, "worktree", "add", "-b", WORK_BRANCH, str(wt), start_ref)
    if add.returncode != 0:
        raise Refusal(
            f"{repo}: git worktree add failed: {(add.stderr or add.stdout).strip()}"
        )
    _copy_local_properties(repo_path, wt)
    return wt


def ensure_branch(repo_path: Path, branch: str) -> str:
    """Never commit to main or master. Branch off instead.

    This was a refusal first, on the reasoning that making the branch is the
    operator's call. That was wrong twice over: it put a manual step in front
    of every fix, and refusing is strictly less safe than branching -- the
    point is to keep commits off the trunk, and branching achieves that
    rather than blocking on it.

    `git checkout -b` carries uncommitted changes onto the new branch, so a
    hand-driven prove with a dirty tree moves cleanly and main stays
    untouched.
    """
    if branch not in PROTECTED_BRANCHES:
        return branch
    have = subprocess.run(["git", "-C", str(repo_path), "rev-parse", "--verify",
                           "--quiet", WORK_BRANCH],
                          capture_output=True, text=True,
                          timeout=GIT_TIMEOUT_S).returncode == 0
    if have:
        subprocess.run(["git", "-C", str(repo_path), "checkout", "-q", WORK_BRANCH],
                       check=True, timeout=GIT_TIMEOUT_S)
    else:
        subprocess.run(["git", "-C", str(repo_path), "checkout", "-q", "-b", WORK_BRANCH],
                       check=True, timeout=GIT_TIMEOUT_S)
    print(f"foreman: {repo_path.name} moved off {branch!r} onto {WORK_BRANCH!r}")
    return WORK_BRANCH


def check_preconditions(repo: str, repo_path: Path) -> Preconditions:
    """Refuse a repo we should not touch.  Deliberately does NOT take the
    lock: locking is the caller's job, held for the whole run.  A check that
    acquires and hands back a lock either leaks it or invites a
    time-of-check/time-of-use gap.
    """
    repo_path = Path(repo_path)
    if not (repo_path / ".git").exists():
        raise Refusal(f"{repo_path} is not a git repository")

    st = subprocess.run(["git", "-C", str(repo_path), "status", "--porcelain"],
                        capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
    if st.returncode != 0:
        raise Refusal(f"git status failed for {repo}: {st.stderr.strip()}")
    if st.stdout.strip():
        raise Refusal(
            f"{repo}: working tree is not clean; commit or stash before a fix "
            f"runs ({len(st.stdout.strip().splitlines())} change(s))"
        )

    br = subprocess.run(["git", "-C", str(repo_path), "rev-parse", "--abbrev-ref", "HEAD"],
                        capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
    if br.returncode != 0:
        raise Refusal(f"git rev-parse failed for {repo}: {br.stderr.strip()}")
    branch = ensure_branch(repo_path, br.stdout.strip() or "(detached)")
    return Preconditions(clean_tree=True, branch=branch, repo_path=repo_path)


_BAD_TEST_NAME_RE = re.compile(r"[\s\x00-\x1f\x7f-\x9f]")


def covering_test_command(repo_path: Path, test_name: str) -> list[str]:
    if test_name.startswith("-") or _BAD_TEST_NAME_RE.search(test_name):
        raise Refusal(f"invalid test name for --tests: {test_name!r}")
    return [str(Path(repo_path) / "gradlew"), ":app:testDebugUnitTest",
            "--tests", test_name]


def parse_junit_reports(results_dir: Path) -> tuple[int | None, int | None]:
    """Parse JUnit XML reports and return (test_count, failures) summed.

    Returns (None, None) when no reports are found, the directory does not
    exist, or any report is malformed — "I could not measure at all", which
    is different from "I measured and there were zero tests". A partial parse
    is never silently returned: one bad file poisons the whole sum.
    """
    results_dir = Path(results_dir)
    if not results_dir.is_dir():
        return None, None
    total_tests = 0
    total_failures = 0
    found = False
    for xml_file in results_dir.glob("TEST-*.xml"):
        found = True
        try:
            tree = ET.parse(xml_file)
        except ET.ParseError:
            return None, None
        root = tree.getroot()
        suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
        if not suites:
            return None, None
        for suite in suites:
            tests = suite.get("tests")
            failures = suite.get("failures")
            if tests is None or failures is None:
                return None, None
            total_tests += int(tests)
            total_failures += int(failures)
    if not found:
        return None, None
    return total_tests, total_failures


def _kill_group(proc: subprocess.Popen) -> None:
    """SIGKILL the step's whole process group, not just the wrapper.

    `start_new_session=True` makes the child a group leader, so a Gradle
    wrapper's children (the JVM, test workers) die with it. `proc.kill()` is
    the fallback for the race where the process is already gone.
    """
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.kill()


def _reap_after_timeout(proc: subprocess.Popen) -> tuple[str, str]:
    """Drain and reap a step killed after its timeout, bounded.

    The direct child's whole process group was just SIGKILLed. A grandchild
    that left the process group can still hold the pipes open, and a process
    stuck in uninterruptible sleep will not reap at once -- so both waits are
    bounded: close our pipe ends, reap what we can, and return instead of
    blocking the prover thread forever. The returned stderr names the escape,
    so the record is not silent about its truncated output.
    """
    try:
        return proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        # A daemonized descendant dodged the group kill and still holds the
        # pipes. There is no more output to read; name why the record may be
        # truncated instead of returning a silent emptiness.
        proc.kill()
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        return "", "step escaped its process group; output may be incomplete"


def _run_step(command: list[str], repo_path: Path) -> tuple[int, str, str, bool, int]:
    """Run one step under its own process group and a hard timeout.

    Returns (exit_code, stdout, stderr, timed_out, timeout_s). On timeout the
    whole group is killed and the child reaped -- the function returns a
    failure, never raises and never leaves a live child behind.
    """
    timeout = step_timeout()
    proc = subprocess.Popen(command, cwd=str(repo_path),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=True)
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_group(proc)
        out, err = _reap_after_timeout(proc)
    if timed_out:
        # Never trust the wrapper's observed exit code on the timeout path:
        # the direct child can have exited 0 while a descendant held the
        # pipes. Lint is judged on its exit code alone, so a 0 here would
        # read as a passing lint step.
        code = -9
    else:
        code = proc.returncode if proc.returncode is not None else -9
    return code, out or "", err or "", timed_out, timeout


def run_gradle(command: list[str], repo_path: Path) -> Step:
    """Run a Gradle command and fill test counts from JUnit XML reports.

    The real ``./gradlew :app:testDebugUnitTest`` prints no test count in
    its log — the measurement is the JUnit XML report under
    ``app/build/test-results/testDebugUnitTest/``.  This function shells
    out, then parses those reports so that the returned ``Step`` has
    ``test_count`` and ``failures`` filled from the machine-readable source
    of truth, never synthesised from stdout.

    A timed-out step is a failed step by name: exit code -9, the captured
    output plus "timed out after Ns" in stdout, and no JUnit parse. Partial
    reports written before the kill are not a measurement, and letting them
    through would let a killed green run read as a passing one.
    """
    results_dir = (Path(repo_path) / "app" / "build" / "test-results"
                   / "testDebugUnitTest")
    if results_dir.is_dir():
        for xml_file in results_dir.glob("TEST-*.xml"):
            try:
                xml_file.unlink()
            except FileNotFoundError:
                pass
    code, out, err, timed_out, timeout = _run_step(command, repo_path)
    if timed_out:
        marker = f"timed out after {timeout}s"
        text = _tail(out)
        stdout = f"{text}\n{marker}" if text else marker
        return Step(command=" ".join(command), exit_code=code,
                    stdout=stdout, stderr=_tail(err),
                    test_count=None, failures=None)

    test_count, failures = parse_junit_reports(results_dir)
    return Step(
        command=" ".join(command),
        exit_code=code,
        stdout=_tail(out),
        stderr=_tail(err),
        test_count=test_count,
        failures=failures,
    )


def prove_from_tree(repo, task_id, repo_path, run, test_name="", scope=(),
                    commit_title="") -> Proof:
    """Everything from "the change is in the working tree" to a Proof.

    The session path arrives here from `prove_entry` after an agent turn; the
    hand-driven path arrives from `prove_task`. The proof must not care which
    -- it is the same revert-in-isolation either way.
    """
    # Consume the agent's scratch marker BEFORE measuring the tree. The marker
    # is itself an untracked file, so leaving it in place makes the tree dirty
    # and `landed` reads True for a run that changed nothing -- which is
    # exactly the already-fixed case this exists to detect.
    marker = repo_path / NAMED_TEST_FILE
    already = bool(marker.is_file()) and _marker_says_already_fixed(repo_path)
    typed = marker.read_text(encoding="utf-8") if marker.is_file() else ""
    if marker.is_file():
        marker.unlink()
    named = test_name or (typed.strip().splitlines()[0].strip() if typed.strip() else "")

    # Measure the working tree, not the index. Any porcelain output means an
    # edit landed. git ls-files (index membership) would miss content edits to
    # already-tracked files — the normal fix.
    dirty = subprocess.run(["git", "-C", str(repo_path), "status", "--porcelain"],
                           capture_output=True, text=True,
                           timeout=GIT_TIMEOUT_S).stdout.strip()
    landed = bool(dirty)
    count = 1 if landed else 0

    if already and not landed:
        subprocess.run(["git", "-C", str(repo_path), "clean", "-fd"],
                       capture_output=True, timeout=GIT_TIMEOUT_S)
        raise AlreadyFixed("the agent reports the defect is already fixed")

    if landed:
        subprocess.run(["git", "-C", str(repo_path), "add", "-A"],
                       check=True, timeout=GIT_TIMEOUT_S)
        subprocess.run(["git", "-C", str(repo_path), "commit", "-qm",
                        format_commit_message(repo, task_id, commit_title)],
                       check=True, timeout=GIT_TIMEOUT_S)

    changed = tuple(_changed_files(repo_path)) if landed else ()
    production = tuple(f for f in changed if not _is_test_file(f))

    test_cmd = covering_test_command(repo_path, named)
    if landed and production:
        subprocess.run(["git", "-C", str(repo_path), "checkout", "HEAD~1", "--",
                        *production], check=True, timeout=GIT_TIMEOUT_S)
        red = run(test_cmd, repo_path)
        subprocess.run(["git", "-C", str(repo_path), "checkout", "HEAD", "--",
                        *production], check=True, timeout=GIT_TIMEOUT_S)
        green = run(test_cmd, repo_path)
    else:
        # Nothing to revert: either a no-op, or a test-only change. One run,
        # and `verify` will refuse the proof rather than let it pass.
        red = green = run(test_cmd, repo_path)

    status = subprocess.run(["git", "-C", str(repo_path), "status", "--porcelain"],
                            capture_output=True, text=True,
                            timeout=GIT_TIMEOUT_S).stdout

    added, removed = _test_churn(repo_path, changed)
    return Proof(
        task_id=task_id, repo=repo,
        red=red, green=green,
        mutation=MutationCheck(count=count, landed=landed),
        files_changed=changed,
        tests_added=added, tests_removed=removed,
        out_of_scope=_out_of_scope(changed, scope),
        commit=_short(repo_path) if landed else "",
        clean_tree=not status.strip(),
        attempts=1,
    )


def check_provable(repo: str, repo_path: Path) -> str:
    """The precondition for a hand-driven prove.

    A hand-driven prove needs a DIRTY tree, because the whole point is that
    the change is already sitting there. Everything else -- the branch move,
    the lock -- is the same for the same reason.
    """
    repo_path = Path(repo_path)
    if not (repo_path / ".git").exists():
        raise Refusal(f"{repo_path} is not a git repository")

    br = subprocess.run(["git", "-C", str(repo_path), "rev-parse", "--abbrev-ref", "HEAD"],
                        capture_output=True, text=True,
                        timeout=GIT_TIMEOUT_S).stdout.strip()
    branch = ensure_branch(repo_path, br or "(detached)")

    dirty = subprocess.run(["git", "-C", str(repo_path), "status", "--porcelain"],
                           capture_output=True, text=True,
                           timeout=GIT_TIMEOUT_S).stdout.strip()
    if not dirty:
        raise Refusal(
            f"{repo}: nothing to prove -- the working tree is clean. Make the "
            f"change first, then prove it."
        )
    return branch


def prove_task(repo: str, task_id: str, repo_path: Path,
               run: Callable[[list[str], Path], Step], test_name: str = "",
               scope: tuple[str, ...] = (), lock_held: bool = False,
               commit_title: str = "") -> Proof:
    """Prove a change a human drove. Same proof, no agent."""
    repo_path = Path(repo_path)
    if lock_held:
        check_provable(repo, repo_path)
        return prove_from_tree(repo, task_id, repo_path, run, test_name, scope,
                               commit_title=commit_title)

    lock = RepoLock(repo, blocking=False)
    try:
        lock.__enter__()
    except BlockingIOError as exc:
        raise Refusal(f"{repo}: another worker holds the lock") from exc
    try:
        check_provable(repo, repo_path)
        return prove_from_tree(repo, task_id, repo_path, run, test_name, scope,
                               commit_title=commit_title)
    finally:
        lock.__exit__(None, None, None)


NAMED_TEST_FILE = ".foreman-test"

# A Gradle log is tens of thousands of lines and the proof stores it. The
# FIRST prove run wrote a 160 KB batch record, almost all of it Gradle noise.
# What a reader needs is the tail, where the failure is; the verdict comes
# from the parsed counts either way, never from this text.
LOG_TAIL = 2000


def _tail(text: str, limit: int = LOG_TAIL) -> str:
    if len(text) <= limit:
        return text
    return "...[truncated]...\n" + text[-limit:]


def _marker_says_already_fixed(repo_path: Path) -> bool:
    marker = repo_path / NAMED_TEST_FILE
    if not marker.is_file():
        return False
    first = marker.read_text(encoding="utf-8").strip().splitlines()
    return bool(first) and first[0].strip().upper().startswith("ALREADY FIXED")


def _named_test(repo_path: Path) -> str:
    """The covering test the agent says it wrote, from a scratch file.

    A fix that ADDS a test cannot be filtered by a name chosen in advance.
    The agent writes the fully-qualified name here; the runner reads it and
    deletes the file so it is never committed.
    """
    marker = repo_path / NAMED_TEST_FILE
    if not marker.is_file():
        return ""
    return marker.read_text(encoding="utf-8").strip().splitlines()[0].strip()


def _is_test_file(path: str) -> bool:
    return "/src/test/" in path or path.startswith("src/test/")


def _test_churn(repo_path: Path, changed: tuple[str, ...]) -> tuple[int, int]:
    """How many test files this fix added and removed.

    signals() reports these, and Review Focus 4 depends on them being real:
    hardcoded zeros made the headline warning unreachable in production.
    """
    added = sum(1 for f in changed if _is_test_file(f) and (repo_path / f).is_file())
    removed = sum(1 for f in changed if _is_test_file(f) and not (repo_path / f).is_file())
    return added, removed


def _out_of_scope(changed: tuple[str, ...], scope: tuple[str, ...]) -> tuple[str, ...]:
    """Withdrawn: always empty. Kept in the schema so records stay loadable.

    The spec asked for out-of-scope edits to be flagged. Measuring it was tried
    and abandoned on evidence: the first real dispatch moved seven strings from
    `.../clock/data/Licenses.kt` into `res/values/strings.xml`, which is
    precisely what the task asked for, and any path rule that compares the two
    calls it out of scope. Sibling matching does not help -- they are not
    siblings. The honest answer is that "did this fix touch something
    surprising" is a judgement, not a path computation.

    `files_changed` already tells the partner exactly what was touched, and the
    wide-fix signal says when there are enough of them to look. Reporting a
    number this cannot measure would be the confidently-wrong instrument the
    whole project exists to avoid.
    """
    return ()


def _changed_files(repo_path: Path) -> list[str]:
    out = subprocess.run(["git", "-C", str(repo_path), "diff", "--name-only", "HEAD~1"],
                         capture_output=True, text=True,
                         timeout=GIT_TIMEOUT_S).stdout
    return [line for line in out.splitlines() if line.strip()]


def _short(repo_path: Path) -> str:
    return subprocess.run(["git", "-C", str(repo_path), "rev-parse", "--short", "HEAD"],
                          capture_output=True, text=True,
                          timeout=GIT_TIMEOUT_S).stdout.strip()
