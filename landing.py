"""Landing: merge an app's foreman/work into its base branch, gated.

Supports both manual Tier-2 landings (`land`) and autonomous 4-tier strict
verification landings (`autoland`), plus whole-branch discard (`discard_branch`)
and append-only post-land `git revert` rollback (`undo_landing`).
"""
from __future__ import annotations

import dataclasses
import hashlib
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

import appstate
import autoland_review
import emu_gate
import emulator
import fieldnotes
import registry
import significance
import kotlin_ast_lint
import slop_lint
from device import DeviceError, Refusal as DeviceRefusal, connect
from gate import run_gate
from runner import (GIT_TIMEOUT_S, Refusal, cleanup_worktree, ensure_worktree,
                    is_linked_worktree, prune_worktrees, worktree_path)

LANDINGS_DIR: Path = appstate.data_path("landings")
REVERTS_DIR: Path = appstate.data_path("reverts")
WORK_BRANCH = "foreman/work"
MAX_AUTOLAND_REPAIRS = 2
GRADLE_LOCK = threading.RLock()


@contextmanager
def _repo_lock(repo: str):
    from sweepbridge import RepoLock
    lock = RepoLock(repo, blocking=False)
    try:
        lock.__enter__()
    except BlockingIOError as exc:
        raise Refusal(f"{repo}: another worker holds the repo lock") from exc
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


def _locked_run(run):
    def _wrapped(cmd, cwd):
        with GRADLE_LOCK:
            return run(cmd, cwd)
    return _wrapped


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resets_path() -> Path:
    return LANDINGS_DIR / "_lineage_resets.json"


def _git(path: Path, *args: str, check: bool = True) -> str:
    p = subprocess.run(["git", "-C", str(path), *args],
                       capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
    if check and p.returncode != 0:
        raise Refusal(f"git {' '.join(args)}: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout


def _has_branch(path: Path, name: str) -> bool:
    """Whether refs/heads/<name> exists, reading refs directly when safe.

    A normal repository keeps branch refs as files under refs/heads or lines
    in packed-refs. Reading those avoids a git process per branch lookup,
    which dominated the idle autoland scan; unusual layouts (gitfile
    worktrees, reftable, unreadable refs) fall back to git rev-parse.
    """
    path = Path(path)
    git_dir = path / ".git"
    try:
        if (git_dir.is_dir() and not (git_dir / "reftable").exists()
                and not (git_dir / "commondir").exists()):
            if (git_dir / "refs" / "heads" / name).is_file():
                return True
            packed = git_dir / "packed-refs"
            want = f"refs/heads/{name}"
            if packed.is_file():
                with packed.open("r", encoding="utf-8") as fh:
                    for line in fh:
                        stripped = line.strip()
                        if not stripped or stripped[0] in "#^":
                            continue
                        parts = stripped.split()
                        if len(parts) == 2 and parts[1] == want:
                            return True
            return False
    except OSError:
        pass
    return subprocess.run(["git", "-C", str(path), "rev-parse", "--verify",
                           "--quiet", f"refs/heads/{name}"],
                          capture_output=True, timeout=GIT_TIMEOUT_S).returncode == 0


def base_branch(path: Path) -> str:
    for name in ("main", "master"):
        if _has_branch(path, name):
            return name
    raise Refusal(f"{Path(path).name}: neither main nor master exists")


def current_branch(path: Path) -> str:
    """The checked-out branch ("HEAD" when detached), reading .git/HEAD directly."""
    path = Path(path)
    git_dir = path / ".git"
    try:
        if (git_dir.is_dir() and not (git_dir / "reftable").exists()
                and not (git_dir / "commondir").exists()):
            head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
            if head.startswith("ref: refs/heads/"):
                branch = head[len("ref: refs/heads/"):]
                if branch:
                    return branch
            elif len(head) == 40 and all(c in "0123456789abcdefABCDEF" for c in head):
                return "HEAD"
    except OSError:
        pass
    return _git(path, "rev-parse", "--abbrev-ref", "HEAD").strip()


def ref_sha(path: Path, ref: str, short: bool = False) -> str:
    args = ["rev-parse"]
    if short:
        args.append("--short")
    args.append(ref)
    return _git(path, *args).strip()


def pending_commits(path: Path) -> list[dict]:
    if not _has_branch(path, WORK_BRANCH):
        return []
    base = base_branch(path)
    out = _git(path, "log", "--format=%h%x1f%s%x1f%cI", f"{base}..{WORK_BRANCH}")
    commits = []
    for line in out.splitlines():
        sha, _, rest = line.partition("\x1f")
        subject, _, when = rest.partition("\x1f")
        commits.append({"sha": sha, "subject": subject, "when": when})
    return commits


def _hidden_shas(repo: str) -> set[str]:
    hidden: set[str] = set()
    for r in _repo_reverts(repo):
        if r.status == "reverted" and r.sha:
            hidden.add(r.sha)
        if r.revert_sha:
            hidden.add(r.revert_sha)
    return hidden


def active_pending_commits(repo: str, path: Path,
                           commits: Sequence[dict] | None = None) -> list[dict]:
    """Commits on `base..foreman/work` excluding discarded shas and their reverts."""
    if commits is None:
        commits = pending_commits(path)
    hidden = _hidden_shas(repo)
    return [c for c in commits if c["sha"] not in hidden]


def lineage_for(commits: Sequence[dict]) -> str:
    """Stable lineage key for a branch's active work across repair commits.

    `pending_commits` is newest-first, so `commits[-1]` is the oldest active
    commit on `base..foreman/work` -- unchanged when `repair.py` appends new
    commits on top, and updated if the original commit is discarded.
    """
    if not commits:
        return ""
    root_sha = str(commits[-1].get("sha", ""))
    return hashlib.sha1(root_sha.encode("utf-8")).hexdigest()[:12]


def repairs_used(repo: str, lineage_id: str) -> int:
    if not lineage_id:
        return 0
    import repair
    forgiven_map = appstate.read_json(_resets_path(), {}, want=dict)
    forgiven = set(forgiven_map.get(f"{repo}:{lineage_id}") or ())
    count = 0
    for r in repair.load_all()[0]:
        if r.repo == repo and getattr(r, "lineage_id", "") == lineage_id and r.id not in forgiven:
            count += 1
    return count


def reset_lineage_repairs(repo: str, lineage_id: str) -> None:
    if not lineage_id:
        return
    import repair
    forgiven_map = appstate.read_json(_resets_path(), {}, want=dict)
    ids = sorted({
        *(forgiven_map.get(f"{repo}:{lineage_id}") or ()),
        *(r.id for r in repair.load_all()[0] if r.repo == repo and getattr(r, "lineage_id", "") == lineage_id),
    })
    forgiven_map[f"{repo}:{lineage_id}"] = ids
    appstate.write_json(_resets_path(), forgiven_map)


def default_clean(repo_path: Path, release_pkg: str = "") -> None:
    """Best-effort disk (`./gradlew clean`) and emulator `.debug` cleanup."""
    repo_path = Path(repo_path)
    gradlew = repo_path / "gradlew"
    if gradlew.is_file():
        with GRADLE_LOCK:
            try:
                subprocess.run([str(gradlew), "clean"], cwd=str(repo_path),
                               capture_output=True, timeout=300)
            except (OSError, subprocess.SubprocessError):
                pass
    if release_pkg:
        try:
            with emu_gate.acquire_emulator_lease(
                emulator.EMU_SERIAL,
                f"clean:{release_pkg}",
                blocking=False,
                wait_for_internal=True,
                wait_timeout_s=emu_gate.CLEAN_WAIT_TIMEOUT_S,
            ):
                try:
                    dev = connect(Path(appstate.ADB_DEFAULT), emulator.EMU_SERIAL)
                    dbg = registry.debug_package(release_pkg)
                    if dev.installed(dbg):
                        dev.uninstall(dbg)
                except (DeviceRefusal, DeviceError, OSError):
                    pass
        except BlockingIOError:
            pass


def status_for(path: Path) -> dict:
    """The panel's per-repo view; never raises."""
    out = {"base": "", "commits": [], "dirty": False, "note": ""}
    try:
        out["base"] = base_branch(path)
        out["commits"] = pending_commits(path)
        out["dirty"] = bool(_git(path, "status", "--porcelain").strip())
    except Refusal as exc:
        out["note"] = str(exc)
    except OSError as exc:
        out["note"] = str(exc)
    return out


@dataclass(frozen=True)
class Landing:
    id: str
    repo: str
    base: str
    from_branch: str
    pre: str
    post: str
    commits: tuple
    status: str
    note: str
    gate: dict | None
    started: str
    finished: str
    mode: str = "manual"
    tier: str = ""
    bundle: str = ""
    review_id: str = ""
    field_note_id: str = ""
    lineage_id: str = ""
    work_tip: str = ""
    findings: tuple = ()
    undone_sha: str = ""
    undone_at: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "commits", tuple(self.commits or ()))
        object.__setattr__(self, "findings", tuple(self.findings or ()))
        gate = self.gate
        if isinstance(gate, dict) and isinstance(gate.get("runs"), list):
            object.__setattr__(self, "gate",
                               {**gate, "runs": tuple(gate["runs"])})


def _path(lid: str) -> Path:
    return LANDINGS_DIR / f"{lid}.json"


def new_id(repo: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{repo}-{stamp}"


def save(l: Landing) -> None:
    appstate.write_json(_path(l.id), dataclasses.asdict(l))


_STR_FIELDS = ("id", "repo", "base", "from_branch", "pre", "post", "status",
               "note", "started", "finished")
_OPT_STR_FIELDS = {
    "mode": "manual",
    "tier": "",
    "bundle": "",
    "review_id": "",
    "field_note_id": "",
    "lineage_id": "",
    "work_tip": "",
    "undone_sha": "",
    "undone_at": "",
}


def load(lid: str) -> Landing:
    raw = appstate.read_json(_path(lid), None, want=dict)
    if raw is None:
        raise ValueError(f"{_path(lid)}: no such landing")
    for field in _STR_FIELDS:
        if not isinstance(raw.get(field), str):
            raise ValueError(f"{_path(lid)}: malformed landing "
                             f"({field} must be a string)")
    for field, default in _OPT_STR_FIELDS.items():
        raw.setdefault(field, default)
        if not isinstance(raw.get(field), str):
            raise ValueError(f"{_path(lid)}: malformed landing "
                             f"({field} must be a string)")
    raw.setdefault("findings", [])
    if not isinstance(raw.get("commits"), list):
        raise ValueError(f"{_path(lid)}: malformed landing "
                         f"(commits must be a list)")
    if not isinstance(raw.get("findings"), list):
        raise ValueError(f"{_path(lid)}: malformed landing "
                         f"(findings must be a list)")
    if raw.get("gate") is not None and not isinstance(raw.get("gate"), dict):
        raise ValueError(f"{_path(lid)}: malformed landing "
                         f"(gate must be an object or null)")
    try:
        return Landing(**raw)
    except TypeError as exc:
        raise ValueError(f"{_path(lid)}: malformed landing ({exc})") from exc


def list_landings() -> list[str]:
    if not LANDINGS_DIR.is_dir():
        return []
    return sorted(
        (
            p.stem
            for p in LANDINGS_DIR.glob("[!.]*.json")
            if not p.name.startswith("_")
        ),
        reverse=True,
    )


def latest_for(repo: str) -> Landing | None:
    for lid in list_landings():
        try:
            l = load(lid)
        except ValueError:
            continue
        if l.repo == repo:
            return l
    return None


def latest_by_repo() -> dict[str, Landing]:
    """Newest landing per repo, loading each record at most once."""
    out: dict[str, Landing] = {}
    for lid in list_landings():
        try:
            l = load(lid)
        except (ValueError, OSError):
            continue
        out.setdefault(l.repo, l)
    return out


def finish(l: Landing, status: str, note: str, post: str = "",
           gate=None, **extra) -> Landing:
    gate_dict = (
        dataclasses.asdict(gate)
        if gate is not None and dataclasses.is_dataclass(gate)
        else gate
    )
    out = replace(l, status=status, note=note[:300], post=post,
                  gate=gate_dict, finished=_stamp(), **extra)
    save(out)
    return out


def new_record(repo: str, base: str, from_branch: str, pre: str,
               commits, *, mode: str = "manual", lineage_id: str = "",
               work_tip: str = "") -> Landing:
    l = Landing(id=new_id(repo), repo=repo, base=base, from_branch=from_branch,
                pre=pre, post="", commits=tuple(commits), status="running",
                note="", gate=None, started=_stamp(), finished="",
                mode=mode, lineage_id=lineage_id, work_tip=work_tip)
    save(l)
    return l


@dataclass(frozen=True)
class Revert:
    id: str
    repo: str
    sha: str
    subject: str
    status: str          # reverted | failed
    note: str
    at: str
    revert_sha: str = ""


def _revert_path(rid: str) -> Path:
    return REVERTS_DIR / f"{rid}.json"


def new_revert_id(repo: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{repo}-{stamp}"


def save_revert(r: Revert) -> None:
    appstate.write_json(_revert_path(r.id), dataclasses.asdict(r))


_REVERT_STR_FIELDS = ("id", "repo", "sha", "subject", "status", "note", "at",
                      "revert_sha")


def load_revert(rid: str) -> Revert:
    raw = appstate.read_json(_revert_path(rid), None, want=dict)
    if raw is None:
        raise ValueError(f"{_revert_path(rid)}: no such revert")
    raw.setdefault("revert_sha", "")
    for field in _REVERT_STR_FIELDS:
        if not isinstance(raw.get(field), str):
            raise ValueError(f"{_revert_path(rid)}: malformed revert "
                             f"({field} must be a string)")
    try:
        return Revert(**raw)
    except TypeError as exc:
        raise ValueError(f"{_revert_path(rid)}: malformed revert "
                         f"({exc})") from exc


def list_reverts() -> list[str]:
    if not REVERTS_DIR.is_dir():
        return []
    ids = (p.stem for p in REVERTS_DIR.glob("[!.]*.json"))
    return sorted(ids, reverse=True)


def _repo_reverts(repo: str) -> list[Revert]:
    out: list[Revert] = []
    for rid in list_reverts():
        if not rid.startswith(f"{repo}-"):
            continue
        try:
            r = load_revert(rid)
        except (ValueError, OSError):
            continue
        if r.repo == repo:
            out.append(r)
    return out


def reverted_shas(repo: str) -> set[str]:
    return {r.sha for r in _repo_reverts(repo) if r.status == "reverted"}


def reverted_revert_shas(repo: str) -> set[str]:
    return {r.revert_sha for r in _repo_reverts(repo) if r.revert_sha}


def revert_commit(repo: str, path: Path, sha: str) -> Revert:
    with _repo_lock(repo):
        path = Path(path)
        if not (path / ".git").exists():
            raise Refusal(f"{path} is not a git repository")
        dirty = _git(path, "status", "--porcelain").strip()
        if dirty:
            raise Refusal(f"{repo}: working tree is not clean "
                          f"({len(dirty.splitlines())} change(s))")
        if sha in reverted_shas(repo):
            raise Refusal(f"{repo}: {sha} is already discarded")
        if sha in reverted_revert_shas(repo):
            raise Refusal(f"{repo}: {sha} is a discard commit")
        match = next((c for c in pending_commits(path) if c["sha"] == sha), None)
        if match is None:
            raise Refusal(f"{repo}: {sha} is not a pending fix")
        wt = ensure_worktree(repo, path, base_branch=base_branch(path))
        wt_dirty = _git(wt, "status", "--porcelain").strip()
        if wt_dirty:
            raise Refusal(f"{repo}: worktree is not clean "
                          f"({len(wt_dirty.splitlines())} change(s))")
        r = Revert(id=new_revert_id(repo), repo=repo, sha=sha,
                   subject=match["subject"], status="reverted", note="",
                   at=_stamp())
        p = subprocess.run(["git", "-C", str(wt), "revert", "--no-edit", sha],
                           capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
        if p.returncode != 0:
            subprocess.run(["git", "-C", str(wt), "revert", "--abort"],
                           capture_output=True, timeout=GIT_TIMEOUT_S)
            note = "revert conflict; resolve by hand"
            if _git(wt, "status", "--porcelain", check=False).strip():
                note += "; tree left mid-conflict"
            r = replace(r, status="failed", note=note)
        else:
            r = replace(r, revert_sha=_git(wt, "rev-parse", "--short", "HEAD",
                                           check=False).strip())
        save_revert(r)
        return r


def discard_branch(
    repo: str, path: Path, *, release_pkg: str = "", clean_fn=None
) -> tuple[Landing, tuple[str, ...]]:
    """Drop `foreman/work` cleanly, mark latest unlanded Landing `discarded`, and return active shas."""
    with _repo_lock(repo):
        path = Path(path)
        if not (path / ".git").exists():
            raise Refusal(f"{path} is not a git repository")
        dirty = _git(path, "status", "--porcelain").strip()
        if dirty:
            raise Refusal(f"{repo}: working tree is not clean ({len(dirty.splitlines())} change(s))")
        if not _has_branch(path, WORK_BRANCH):
            raise Refusal(f"{repo}: no {WORK_BRANCH} branch")
        base = base_branch(path)
        all_commits = pending_commits(path)
        active_shas = tuple(c["sha"] for c in active_pending_commits(repo, path, all_commits))
        pre = ref_sha(path, base)
        cleanup_worktree(repo, path)
        if current_branch(path) == WORK_BRANCH:
            _git(path, "checkout", "-q", base)
        _git(path, "branch", "-D", WORK_BRANCH)

        latest = latest_for(repo)
        if latest is not None and latest.status in ("held", "failed", "exhausted", "infra_failed"):
            rec = finish(latest, "discarded", "branch discarded by operator", gate=latest.gate)
        else:
            rec = new_record(repo, base, WORK_BRANCH, pre, all_commits)
            rec = finish(rec, "discarded", "branch discarded by operator")
        (clean_fn or default_clean)(path, release_pkg)
        return rec, active_shas


def preconditions(repo: str, path: Path) -> tuple[str, str, list[dict]]:
    """Everything that must hold before a landing touches anything."""
    path = Path(path)
    if not (path / ".git").exists():
        raise Refusal(f"{path} is not a git repository")
    # Check the branch first: most apps have no work branch, and the pure
    # ref read above answers this without spawning git status for each repo.
    if not _has_branch(path, WORK_BRANCH):
        raise Refusal(f"{repo}: no {WORK_BRANCH} branch")
    dirty = _git(path, "status", "--porcelain").strip()
    if dirty:
        raise Refusal(f"{repo}: working tree is not clean "
                      f"({len(dirty.splitlines())} change(s))")
    wt = worktree_path(repo)
    if is_linked_worktree(wt, path):
        wt_dirty = _git(wt, "status", "--porcelain").strip()
        if wt_dirty:
            raise Refusal(f"{repo}: worktree is not clean "
                          f"({len(wt_dirty.splitlines())} change(s))")
    base = base_branch(path)
    commits = pending_commits(path)
    if not commits:
        raise Refusal(f"{repo}: nothing to land on {base}")
    return base, current_branch(path), commits


def land(repo: str, path: Path, run, record: Landing | None = None,
         *, decisions: Sequence[dict] = (), clean_fn=None) -> Landing:
    with _repo_lock(repo):
        path = Path(path)
        srun = _locked_run(run)
        base, from_branch, commits = preconditions(repo, path)
        wt = ensure_worktree(repo, path, base_branch=base)
        primary_branch = base if from_branch == WORK_BRANCH else from_branch
        active = active_pending_commits(repo, path, commits)
        lineage = lineage_for(active or commits)
        pre = ref_sha(path, base)
        work_tip = ref_sha(path, WORK_BRANCH, short=True)
        if record is None:
            record = new_record(repo, base, from_branch, pre, commits,
                                mode="manual", lineage_id=lineage, work_tip=work_tip)
        elif record.pre != pre or record.work_tip != work_tip or record.lineage_id != lineage:
            record = replace(record, pre=pre, work_tip=work_tip, lineage_id=lineage)
            save(record)

        def restore() -> None:
            subprocess.run(["git", "-C", str(path), "merge", "--abort"],
                           capture_output=True, timeout=GIT_TIMEOUT_S)
            cur = _git(path, "rev-parse", "--abbrev-ref", "HEAD", check=False).strip()
            if cur == base:
                subprocess.run(["git", "-C", str(path), "reset", "--hard", pre],
                               capture_output=True, timeout=GIT_TIMEOUT_S)
            if primary_branch and primary_branch != WORK_BRANCH and cur != primary_branch:
                subprocess.run(["git", "-C", str(path), "checkout", "-q", primary_branch],
                               capture_output=True, timeout=GIT_TIMEOUT_S)

        try:
            is_ff = subprocess.run(
                ["git", "-C", str(path), "merge-base", "--is-ancestor", base, WORK_BRANCH],
                capture_output=True, timeout=GIT_TIMEOUT_S,
            ).returncode == 0
            if is_ff:
                gate = run_gate(wt, srun)
                if not gate.passed:
                    return finish(record, "failed", f"gate: {gate.reason}", gate=gate,
                                  tier="gate")
                if current_branch(path) != base:
                    _git(path, "checkout", "-q", base)
                ff = subprocess.run(["git", "-C", str(path), "merge", "--ff-only",
                                     WORK_BRANCH], capture_output=True, text=True,
                                    timeout=GIT_TIMEOUT_S)
                if ff.returncode != 0:
                    restore()
                    return finish(record, "failed", "merge conflict; resolve by hand",
                                  tier="merge")
            else:
                if current_branch(path) != base:
                    _git(path, "checkout", "-q", base)
                m = subprocess.run(["git", "-C", str(path), "merge", "--no-edit",
                                    WORK_BRANCH], capture_output=True, text=True,
                                   timeout=GIT_TIMEOUT_S)
                if m.returncode != 0:
                    restore()
                    return finish(record, "failed", "merge conflict; resolve by hand",
                                  tier="merge")
                gate = run_gate(path, srun)
                if not gate.passed:
                    restore()
                    return finish(record, "failed", f"gate: {gate.reason}", gate=gate,
                                  tier="gate")
            post = ref_sha(path, base, short=True)
            out = finish(record, "passed", "", post=post, gate=gate,
                         field_note_id=record.id)
            note_commits = active or commits
            fn = fieldnotes.fallback_note(
                out.id, repo, base, pre[:10], post, note_commits, landed_at=out.finished
            )
            if decisions:
                fn = replace(fn, decisions=tuple(decisions))
            fieldnotes.save(fn)
            cleanup_worktree(repo, path)
            subprocess.run(["git", "-C", str(path), "branch", "-d", WORK_BRANCH],
                           capture_output=True, timeout=GIT_TIMEOUT_S)
            (clean_fn or default_clean)(path, "")
            return out
        except Exception as exc:                              # noqa: BLE001
            restore()
            return finish(record, "failed", f"{type(exc).__name__}: {exc}")


_UI_PATH_TOKENS = (
    "/ui/", "/res/", "androidmanifest.xml", "activity", "screen",
    "theme", "dialog", "hint", "overlay", "widget", "compose",
    "family-ui", "layout", "navigation", "nav/",
)


def needs_emu_walk(files_changed: Sequence[str]) -> bool:
    """False when every changed file is a test, doc, or non-UI backend file."""
    if not files_changed:
        return True
    for raw in files_changed:
        norm = str(raw).replace("\\", "/").strip()
        low = norm.lower()
        if not low:
            continue
        if (low.endswith(".md") or low.endswith(".txt") or low.endswith(".gitignore")
                or "/src/test/" in low or low.startswith("src/test/")
                or low.endswith("test.kt")):
            continue
        if "/src/main/" in low or low.startswith("src/main/"):
            if any(tok in low for tok in _UI_PATH_TOKENS):
                return True
            continue
        return True
    return False


def _reusable_emu_bundle(repo: str, work_tip: str) -> str:
    """Return an existing passed Tier 3 bundle for `(repo, work_tip)`, if still on disk."""
    if not work_tip:
        return ""
    for lid in list_landings():
        try:
            rec = load(lid)
        except ValueError:
            continue
        if rec.repo != repo or rec.work_tip != work_tip:
            continue
        if rec.bundle and rec.tier in ("review", "merge"):
            if (appstate.RUNS_DIR / rec.bundle / "meta.json").is_file():
                return rec.bundle
    return ""


def autoland(
    repo: str,
    path: Path,
    run,
    *,
    release_pkg: str,
    client,
    model: dict | None,
    reviewer_model: dict | None = None,
    task_summaries: Sequence[str] = (),
    task_specs: Sequence[str] = (),
    decisions: Sequence[dict] = (),
    approve_significant_tip: str = "",
    emu_runner=None,
    review_runner=None,
    clean_fn=None,
    record: Landing | None = None,
) -> Landing:
    """Run the 4-tier verification gate and auto-merge `foreman/work` onto `base`."""
    with _repo_lock(repo):
        path = Path(path)
        srun = _locked_run(run)
        base, from_branch, all_commits = preconditions(repo, path)
        wt = ensure_worktree(repo, path, base_branch=base)
        primary_branch = base if from_branch == WORK_BRANCH else from_branch
        active = active_pending_commits(repo, path, all_commits)
        if not active:
            raise Refusal(f"{repo}: no active pending commits on {WORK_BRANCH}")
        pre = ref_sha(path, base)
        work_tip = ref_sha(path, WORK_BRANCH, short=True)
        lineage = lineage_for(active)

        if record is None:
            record = new_record(
                repo, base, from_branch, pre, active,
                mode="auto", lineage_id=lineage, work_tip=work_tip,
            )
        else:
            record = replace(
                record, pre=pre, commits=tuple(active), mode="auto",
                lineage_id=lineage, work_tip=work_tip,
            )
            save(record)

        def fail_or_exhaust(note: str, *, tier: str, gate=None, bundle: str = "",
                            review_id: str = "", findings: Sequence[dict] = ()) -> Landing:
            status = (
                "exhausted"
                if repairs_used(repo, lineage) >= MAX_AUTOLAND_REPAIRS
                else "failed"
            )
            return finish(
                record, status, note, gate=gate, tier=tier, bundle=bundle,
                review_id=review_id, findings=tuple(findings),
            )

        def restore_work() -> None:
            subprocess.run(["git", "-C", str(path), "merge", "--abort"],
                           capture_output=True, timeout=GIT_TIMEOUT_S)
            cur = _git(path, "rev-parse", "--abbrev-ref", "HEAD", check=False).strip()
            if cur == base:
                subprocess.run(["git", "-C", str(path), "reset", "--hard", pre],
                               capture_output=True, timeout=GIT_TIMEOUT_S)
            if primary_branch and primary_branch != WORK_BRANCH and cur != primary_branch:
                subprocess.run(["git", "-C", str(path), "checkout", "-q", primary_branch],
                               capture_output=True, timeout=GIT_TIMEOUT_S)

        try:
            diff_text = _git(wt, "-c", "color.ui=false", "diff", f"{base}..{WORK_BRANCH}")
            files_changed = [
                ln.strip()
                for ln in _git(wt, "diff", "--name-only", f"{base}..{WORK_BRANCH}").splitlines()
                if ln.strip()
            ]
            approved = bool(
                approve_significant_tip
                and (
                    approve_significant_tip == work_tip
                    or work_tip.startswith(approve_significant_tip)
                    or approve_significant_tip.startswith(work_tip)
                )
            )

            # Significance guard (pre-gate)
            if not approved:
                reasons = significance.check_diff(diff_text, files_changed)
                if reasons:
                    return finish(record, "held", "; ".join(reasons), tier="significance")

            # Tier 2a: deterministic anti-slop static diff + Kotlin AST check (fast fail before Gradle)
            slop_report = slop_lint.check_diff(diff_text, files_changed)
            ast_report = kotlin_ast_lint.check_files(wt, files_changed)
            combined_blockers = slop_report.blockers + ast_report.blockers
            combined_warnings = slop_report.warnings + ast_report.warnings
            if combined_blockers:
                slop_dicts = tuple(dataclasses.asdict(f) for f in combined_blockers)
                parts = [p for p in (
                    slop_report.summary if not slop_report.passed else "",
                    ast_report.summary if not ast_report.passed else "",
                ) if p]
                return fail_or_exhaust(
                    f"slop: {'; '.join(parts)}",
                    tier="slop",
                    findings=slop_dicts,
                )

            # Tier 2b: two-step JVM + Lint gate on foreman/work inside worktree
            gate = run_gate(wt, srun)
            if not gate.passed:
                return fail_or_exhaust(f"gate: {gate.reason}", tier="gate", gate=gate)

            # Tier 3: blind targeted TT9 emulator walk + deterministic checker
            if emu_runner is None and not needs_emu_walk(files_changed):
                emu_out = emu_gate.EmuOutcome(
                    "passed", "", None, "emulator walk skipped (non-UI diff)",
                )
            elif emu_runner is None and (reused := _reusable_emu_bundle(repo, work_tip)):
                emu_out = emu_gate.EmuOutcome(
                    "passed", reused, None, f"reused passed Tier 3 bundle {reused}",
                )
            else:
                emu_cb = emu_runner or emu_gate.run_emu_gate
                emu_out = emu_cb(
                    repo=repo,
                    repo_path=wt,
                    release_pkg=release_pkg,
                    client=client,
                    model=model,
                    run=srun,
                    commits=active,
                    task_summaries=task_summaries,
                    files_changed=files_changed,
                )
            if emu_out.status == "infra_failed":
                return finish(
                    record, "infra_failed", f"emulator: {emu_out.note}",
                    gate=gate, tier="emulator", bundle=emu_out.bundle,
                )
            if emu_out.status != "passed":
                f_dicts = tuple(
                    dataclasses.asdict(f)
                    for f in (emu_out.report.findings if emu_out.report else ())
                )
                return fail_or_exhaust(
                    f"emulator: {emu_out.note}",
                    tier="emulator", gate=gate, bundle=emu_out.bundle, findings=f_dicts,
                )

            # Tier 4: independent adversarial spec & contract reviewer
            rev_cb = review_runner or autoland_review.run_review
            bundle_root = (
                appstate.RUNS_DIR / emu_out.bundle if emu_out.bundle else wt
            )
            review_check_summary = emu_out.note
            if combined_warnings:
                warn_lines = "; ".join(
                    f"[{w.rule_id}] {w.file}:{w.line} {w.summary}"
                    for w in combined_warnings[:5]
                )
                review_check_summary = f"{review_check_summary} | static maintainability warnings: {warn_lines}"
            rev_out = rev_cb(
                landing_id=record.id,
                repo=repo,
                repo_path=wt,
                client=client,
                model=reviewer_model if reviewer_model is not None else model,
                diff_text=diff_text,
                commits=active,
                task_specs=task_specs,
                bundle_root=bundle_root,
                check_summary=review_check_summary,
                approve_significant=approved,
            )
            if rev_out.status == "infra_failed":
                return finish(
                    record, "infra_failed", f"review: {rev_out.note}",
                    gate=gate, tier="review", bundle=emu_out.bundle,
                    review_id=rev_out.review_id,
                )
            has_blocker = any(
                isinstance(i, dict) and i.get("severity") == "blocker"
                for i in (rev_out.issues or ())
            )
            if rev_out.status == "fail" or has_blocker:
                return fail_or_exhaust(
                    f"review: {rev_out.note}",
                    tier="review", gate=gate, bundle=emu_out.bundle,
                    review_id=rev_out.review_id, findings=rev_out.issues,
                )
            if rev_out.status == "significant" and not approved:
                return finish(
                    record, "held",
                    f"significant: {rev_out.significance_reason or rev_out.note}",
                    gate=gate, tier="review", bundle=emu_out.bundle,
                    review_id=rev_out.review_id,
                )
            if rev_out.status not in ("pass", "significant"):
                return fail_or_exhaust(
                    f"review: {rev_out.note}",
                    tier="review", gate=gate, bundle=emu_out.bundle,
                    review_id=rev_out.review_id, findings=rev_out.issues,
                )

            # Verify read-only Tier 3/4 sessions did not dirty, switch, or advance foreman/work
            post_walk_branch = current_branch(wt)
            post_walk_dirty = _git(wt, "status", "--porcelain").strip()
            post_walk_tip = ref_sha(wt, WORK_BRANCH, short=True)
            if post_walk_branch != WORK_BRANCH or post_walk_dirty or post_walk_tip != work_tip:
                if post_walk_branch != WORK_BRANCH:
                    co = subprocess.run(
                        ["git", "-C", str(wt), "checkout", "-f", WORK_BRANCH],
                        capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
                    )
                    if co.returncode != 0:
                        detail = (co.stderr or co.stdout or "").strip()
                        suffix = f": {detail}" if detail else ""
                        return fail_or_exhaust(
                            f"read-only verification mutated work tree; checkout back to {WORK_BRANCH} failed{suffix}",
                            tier="review", gate=gate, bundle=emu_out.bundle,
                            review_id=rev_out.review_id,
                        )
                restored_branch = current_branch(wt)
                if restored_branch != WORK_BRANCH:
                    return fail_or_exhaust(
                        f"read-only verification mutated work tree; checkout back to {WORK_BRANCH} failed (still on {restored_branch or 'unknown'})",
                        tier="review", gate=gate, bundle=emu_out.bundle,
                        review_id=rev_out.review_id,
                    )
                subprocess.run(["git", "-C", str(wt), "reset", "--hard", work_tip],
                               capture_output=True, timeout=GIT_TIMEOUT_S)
                subprocess.run(["git", "-C", str(wt), "clean", "-fd"],
                               capture_output=True, timeout=GIT_TIMEOUT_S)
                return fail_or_exhaust(
                    "read-only verification mutated work tree; reset cleanly",
                    tier="review", gate=gate, bundle=emu_out.bundle,
                    review_id=rev_out.review_id,
                )

            # Merge into base on primary checkout
            live_pre = ref_sha(path, base)
            if live_pre != pre:
                pre = live_pre
                record = replace(record, pre=pre)
                save(record)
            if current_branch(path) != base:
                _git(path, "checkout", "-q", base)
            ff = subprocess.run(["git", "-C", str(path), "merge", "--ff-only",
                                 WORK_BRANCH], capture_output=True, text=True,
                                timeout=GIT_TIMEOUT_S)
            if ff.returncode != 0:
                m = subprocess.run(["git", "-C", str(path), "merge", "--no-edit",
                                    WORK_BRANCH], capture_output=True, text=True,
                                   timeout=GIT_TIMEOUT_S)
                if m.returncode != 0:
                    restore_work()
                    return fail_or_exhaust("merge conflict; resolve by hand",
                                           tier="merge", gate=gate,
                                           bundle=emu_out.bundle,
                                           review_id=rev_out.review_id)
                gate = run_gate(path, srun)
                if not gate.passed:
                    restore_work()
                    return fail_or_exhaust(f"gate: {gate.reason}", tier="gate",
                                           gate=gate, bundle=emu_out.bundle,
                                           review_id=rev_out.review_id)

            post = ref_sha(path, base, short=True)
            out = finish(
                record, "passed", "", post=post, gate=gate,
                bundle=emu_out.bundle, review_id=rev_out.review_id,
                field_note_id=record.id,
            )
            fn = fieldnotes.FieldNote(
                id=out.id,
                repo=repo,
                base=base,
                pre_sha=pre[:10],
                post_sha=post,
                commits=tuple(active),
                headline=rev_out.headline,
                what_changed=rev_out.what_changed,
                look_for_on_device=rev_out.look_for_on_device,
                decisions=tuple(decisions),
                bundle_id=emu_out.bundle,
                landed_at=out.finished,
            )
            fieldnotes.save(fn)
            cleanup_worktree(repo, path)
            subprocess.run(["git", "-C", str(path), "branch", "-d", WORK_BRANCH],
                           capture_output=True, timeout=GIT_TIMEOUT_S)
            (clean_fn or default_clean)(path, release_pkg)
            return out
        except Exception as exc:                              # noqa: BLE001
            restore_work()
            return finish(record, "failed", f"{type(exc).__name__}: {exc}")


def undo_landing(
    landing_id: str, path: Path, run, *, release_pkg: str = "", clean_fn=None
) -> Landing:
    """Append a `git revert` on `base` undoing a passed landing, re-gated."""
    repo = load(landing_id).repo
    with _repo_lock(repo):
        rec = load(landing_id)
        if rec.status != "passed" or not rec.post:
            raise Refusal(f"{rec.repo}: landing {landing_id} is not a passed landing")
        if rec.undone_sha:
            raise Refusal(f"{rec.repo}: landing {landing_id} was already undone ({rec.undone_sha})")
        path = Path(path)
        srun = _locked_run(run)
        if not (path / ".git").exists():
            raise Refusal(f"{path} is not a git repository")
        dirty = _git(path, "status", "--porcelain").strip()
        if dirty:
            raise Refusal(f"{rec.repo}: working tree is not clean ({len(dirty.splitlines())} change(s))")

        prev_branch = current_branch(path)
        _git(path, "checkout", "-q", rec.base)
        head_before = ref_sha(path, rec.base)

        def rollback_base() -> None:
            subprocess.run(["git", "-C", str(path), "revert", "--abort"],
                           capture_output=True, timeout=GIT_TIMEOUT_S)
            subprocess.run(["git", "-C", str(path), "reset", "--hard", head_before],
                           capture_output=True, timeout=GIT_TIMEOUT_S)
            if prev_branch and prev_branch != rec.base and _has_branch(path, prev_branch):
                subprocess.run(["git", "-C", str(path), "checkout", "-q", prev_branch],
                               capture_output=True, timeout=GIT_TIMEOUT_S)

        try:
            pre_full = ref_sha(path, rec.pre)
            post_full = ref_sha(path, rec.post)
            parents = _git(path, "rev-list", "--parents", "-n", "1", post_full).strip().split()[1:]
            merges_in_range = _git(path, "rev-list", "--merges", f"{pre_full}..{post_full}").strip()

            if len(parents) > 1 and pre_full in parents:
                parent_num = str(parents.index(pre_full) + 1)
                p = subprocess.run(
                    ["git", "-C", str(path), "revert", "--no-edit", "-m", parent_num, post_full],
                    capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
                )
                if p.returncode != 0:
                    raise Refusal(f"{rec.repo}: undo revert conflict on {rec.base}; resolve by hand")
            elif len(parents) == 1 and not merges_in_range:
                p = subprocess.run(
                    ["git", "-C", str(path), "revert", "--no-edit", "--no-commit",
                     f"{pre_full}..{post_full}"],
                    capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
                )
                if p.returncode != 0:
                    raise Refusal(f"{rec.repo}: undo revert conflict on {rec.base}; resolve by hand")
                c = subprocess.run(
                    ["git", "-C", str(path), "commit", "-qm",
                     f"Revert landing {rec.id} ({rec.post})"],
                    capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
                )
                if c.returncode != 0:
                    raise Refusal(f"{rec.repo}: undo commit failed ({c.stderr.strip() or c.stdout.strip()})")
            else:
                patch_proc = subprocess.run(
                    ["git", "-C", str(path), "diff", "--binary", "--full-index", post_full, pre_full],
                    capture_output=True, timeout=GIT_TIMEOUT_S,
                )
                if patch_proc.returncode != 0:
                    raise Refusal(f"{rec.repo}: could not compute undo diff on {rec.base}")
                if patch_proc.stdout:
                    ap = subprocess.run(
                        ["git", "-C", str(path), "apply", "--3way", "--index"],
                        input=patch_proc.stdout,
                        capture_output=True, timeout=GIT_TIMEOUT_S,
                    )
                    unmerged = _git(path, "diff", "--name-only", "--diff-filter=U", check=False).strip()
                    if ap.returncode != 0 or unmerged:
                        raise Refusal(f"{rec.repo}: undo revert conflict on {rec.base}; resolve by hand")
                c = subprocess.run(
                    ["git", "-C", str(path), "commit", "--allow-empty", "-qm",
                     f"Revert landing {rec.id} ({rec.post})"],
                    capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
                )
                if c.returncode != 0:
                    raise Refusal(f"{rec.repo}: undo commit failed ({c.stderr.strip() or c.stdout.strip()})")

            gate = run_gate(path, srun)
            if not gate.passed:
                raise Refusal(f"{rec.repo}: undo failed gate ({gate.reason}); {rec.base} left unchanged")
        except Exception:
            rollback_base()
            raise

        revert_sha = ref_sha(path, rec.base, short=True)
        stamp = _stamp()
        updated = replace(rec, undone_sha=revert_sha, undone_at=stamp)
        save(updated)
        fieldnotes.mark_undone(rec.id, revert_sha, undone_at=stamp)
        (clean_fn or default_clean)(path, release_pkg)
        return updated


def reconcile_interrupted(path_for) -> int:
    """A running landing at start-up is stale; put the repo back."""
    n = 0
    for lid in list_landings():
        try:
            l = load(lid)
        except ValueError:
            continue
        if l.status != "running":
            continue
        try:
            path = Path(path_for(l.repo))
        except (Refusal, ValueError, OSError) as exc:
            finish(l, "failed",
                   f"interrupted: cannot resolve {l.repo}: {exc}")
            n += 1
            continue
        if (path / ".git").exists():
            if not _has_branch(path, l.from_branch) or not _has_branch(path, WORK_BRANCH):
                cleanup_worktree(l.repo, path)
                finish(l, "failed",
                       "interrupted: the fix branch is gone; base left as found")
                n += 1
                continue
            subprocess.run(["git", "-C", str(path), "merge", "--abort"],
                           capture_output=True, timeout=GIT_TIMEOUT_S)
            cur = _git(path, "rev-parse", "--abbrev-ref", "HEAD",
                       check=False).strip()
            if cur == l.base and l.pre:
                subprocess.run(["git", "-C", str(path), "reset", "--hard", l.pre],
                               capture_output=True, timeout=GIT_TIMEOUT_S)
                cur = l.base
            if cur == l.base and not (
                l.from_branch == WORK_BRANCH and is_linked_worktree(worktree_path(l.repo), path)
            ):
                subprocess.run(["git", "-C", str(path), "checkout", "-q",
                                l.from_branch], capture_output=True,
                               timeout=GIT_TIMEOUT_S)
            prune_worktrees(path)
        finish(l, "failed", "interrupted: the server restarted while this ran")
        n += 1
    return n
