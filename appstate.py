"""Paths, atomic JSON write, and the strict-read contract.

The strict-read rule is ported from sweep/state.py and is the reason this
module exists at all:

* absent  -> the caller's default, silently. An unread queue is not an error.
* unparseable -> ValueError naming the file. A truncated file must never
  read as an empty one, because the caller would then report "nothing to do".
* wrong container -> ValueError naming the file.

foreman writes only inside its own directory (spec constraint 7), so there is
no repo-relative state here and no forbidden-name handling to inherit.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import tempfile
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path

FOREMAN_ROOT = Path(__file__).resolve().parent
_DATA_DIR_OVERRIDE: Path | None = None
_LOCK_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]")


def data_dir() -> Path:
    """Resolve the mutable runtime data root.

    Order:
    1. Explicit override via `set_data_dir(path)`.
    2. `FOREMAN_DATA_DIR` environment variable.
    3. Legacy `FOREMAN_ROOT` when `foreman.json` or `runs/` already lives there.
    4. `$XDG_DATA_HOME/foreman` (default `~/.local/share/foreman`).
    """
    if _DATA_DIR_OVERRIDE is not None:
        return _DATA_DIR_OVERRIDE
    env_dir = os.environ.get("FOREMAN_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    if (FOREMAN_ROOT / "foreman.json").exists() or (FOREMAN_ROOT / "runs").is_dir():
        return FOREMAN_ROOT
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "foreman"


def data_path(*parts: str) -> Path:
    """Return a path inside the active runtime data directory."""
    return data_dir().joinpath(*parts)


def set_data_dir(path: Path | None) -> Path:
    """Override the runtime data root and update module-level path globals."""
    global _DATA_DIR_OVERRIDE, DATA_DIR, RUNS_DIR, DECISIONS_DIR
    _DATA_DIR_OVERRIDE = Path(path).expanduser() if path is not None else None
    resolved = data_dir()
    DATA_DIR = resolved
    RUNS_DIR = resolved / "runs"
    DECISIONS_DIR = resolved / "decisions"
    return resolved


@contextmanager
def file_lock(name: str):
    """Acquire an exclusive advisory flock under `data_dir() / '.locks'`."""
    safe = _LOCK_NAME_RE.sub("_", name).strip(".") or "default"
    lock_dir = data_dir() / ".locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / f"{safe}.lock"
    with open(lock_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield lock_path
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _default_adb() -> str:
    """Resolve `adb` from Android SDK env vars, PATH, or standard SDK path."""
    for var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        sdk = os.environ.get(var, "").strip()
        if sdk:
            cand = Path(sdk) / "platform-tools" / "adb"
            if cand.is_file():
                return str(cand)
    found = shutil.which("adb")
    if found:
        return found
    return str(Path.home() / "Android" / "Sdk" / "platform-tools" / "adb")


# The family's handset tooling path. The roam CLI's --adb default and the
# probe brief both read it, so the two cannot drift to different binaries.
ADB_DEFAULT = _default_adb()

# Every spawned agent session may reach anything under the developer's tree.
# The external_directory rule cannot express read-only (OPENCODE-SERVICE.md,
# "Probe permissions (measured)"), so the briefs' "only edit your task's
# repo" line is what keeps writes in bounds -- the same discipline shell
# already needs. Before this, fix sessions had no external_directory at all
# and parked on the first read of a sibling repo or of foreman itself.
DEVELOPMENT_ROOT = Path.home() / "Development"


def guidelines_path(dev_root: Path | None = None) -> Path:
    """Locate the family keypad contract, preferring `family-ui/docs/guidelines.md`."""
    root = Path(dev_root) if dev_root is not None else DEVELOPMENT_ROOT
    preferred = root / "family-ui" / "docs" / "guidelines.md"
    if preferred.is_file():
        return preferred
    return root / "family" / "guidelines.md"


def development_permission() -> dict:
    """A fresh allow rule for the whole Development tree (see above)."""
    return {"action": "external_directory",
            "resource": str(DEVELOPMENT_ROOT / "*"), "effect": "allow"}


def _external_dir_rule(path: Path) -> dict:
    return {
        "action": "external_directory",
        "resource": str(Path(path) / "*"),
        "effect": "allow",
    }


def _append_external_dirs(rules: list[dict], dirs: Sequence[Path]) -> None:
    seen = {r["resource"] for r in rules if r.get("action") == "external_directory"}
    for d in dirs:
        if d is None:
            continue
        ext = _external_dir_rule(d)
        if ext["resource"] not in seen:
            rules.append(ext)
            seen.add(ext["resource"])


def _base_inspection_rules(repo_path: Path, extra_dirs: Sequence[Path] = ()) -> list[dict]:
    """Read-only repo inspection rules without any `shell` allow or deny rules."""
    rules = [
        {"action": "read", "resource": "*", "effect": "allow"},
        {"action": "glob", "resource": "*", "effect": "allow"},
        {"action": "grep", "resource": "*", "effect": "allow"},
    ]
    _append_external_dirs(rules, (repo_path, guidelines_path().parent, *extra_dirs))
    return rules


def read_only_permissions(repo_path: Path, extra_dirs: Sequence[Path] = ()) -> list[dict]:
    """Scoped read-only repo inspection permissions.

    Grants `read`, `glob`, `grep`, and `external_directory` for `repo_path`,
    `guidelines_path().parent`, and `extra_dirs`, and explicitly denies
    `shell: *` as belt-and-braces against pre-allowed host environments.
    """
    rules = _base_inspection_rules(repo_path, extra_dirs=extra_dirs)
    rules.append({"action": "shell", "resource": "*", "effect": "deny"})
    return rules


def probe_permissions(
    repo_path: Path,
    walk_dir: Path | None = None,
    *,
    adb_bin: str = "",
    serial: str = "",
    debug_pkg: str = "",
    allow_grant: bool = False,
) -> list[dict]:
    """Read-only repo inspection plus scoped `walkctl.py` and `adb` shell access."""
    rules = _base_inspection_rules(
        repo_path,
        extra_dirs=(walk_dir,) if walk_dir is not None else (),
    )
    walkctl = FOREMAN_ROOT / "walkctl.py"
    rules.extend([
        {"action": "shell", "resource": f"python3 {walkctl} *", "effect": "allow"},
        {"action": "shell", "resource": "python3 walkctl.py *", "effect": "allow"},
    ])
    target_serial = (serial or "").strip()
    if target_serial:
        adb = (adb_bin or "").strip() or ADB_DEFAULT
        adb_prefix = f"{adb} -s {target_serial} shell"
        rules.extend([
            {"action": "shell", "resource": f"{adb_prefix} logcat -d*", "effect": "allow"},
            {"action": "shell", "resource": f"{adb_prefix} dumpsys *", "effect": "allow"},
        ])
        pkg = (debug_pkg or "").strip()
        if allow_grant and pkg:
            rules.extend([
                {"action": "shell", "resource": f"{adb_prefix} pm grant {pkg} *", "effect": "allow"},
                {
                    "action": "shell",
                    "resource": f"{adb_prefix} appops set {pkg} MANAGE_EXTERNAL_STORAGE allow",
                    "effect": "allow",
                },
            ])
    return rules


def coding_permissions(worktree_path: Path, extra_dirs: Sequence[Path] = ()) -> list[dict]:
    """Permissions for coding and repair sessions inside a managed worktree."""
    rules: list[dict] = []
    _append_external_dirs(rules, (worktree_path, guidelines_path().parent, *extra_dirs))
    rules.append({"action": "shell", "resource": "*", "effect": "allow"})
    return rules

DATA_DIR = data_dir()
RUNS_DIR = data_path("runs")
DECISIONS_DIR = data_path("decisions")


def write_json(path: Path, obj: object) -> None:
    """Write JSON atomically: a reader never observes a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, indent=2, sort_keys=True) + "\n"
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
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


def read_json(path: Path, default: object, want: type | None = None):
    """Strict read: absent is silent, unparseable raises naming the file."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    try:
        obj = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"{path}: unparseable JSON ({exc})") from exc
    if want is not None and not isinstance(obj, want):
        raise ValueError(
            f"{path}: expected {want.__name__}, found {type(obj).__name__}"
        )
    return obj
