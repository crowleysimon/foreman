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

import json
import os
import shutil
import tempfile
from pathlib import Path

FOREMAN_ROOT = Path(__file__).resolve().parent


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

RUNS_DIR = FOREMAN_ROOT / "runs"
DECISIONS_DIR = FOREMAN_ROOT / "decisions"


def write_json(path: Path, obj: object) -> None:
    """Write JSON atomically: a reader never observes a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, indent=2, sort_keys=True) + "\n"
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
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
