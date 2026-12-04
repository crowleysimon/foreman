"""Standalone state primitives used when sibling `../sweep` is not present."""
from __future__ import annotations

import errno
import fcntl
import json
import os
import tempfile
from pathlib import Path

_STATE_ROOT = Path(__file__).resolve().parent.parent / ".sweep_state"

QUEUE_DIR = _STATE_ROOT / "queues"
FINDINGS_PATH = _STATE_ROOT / "findings.json"
LOCKS_DIR = _STATE_ROOT / "locks"

_RECORD_ERRORS = (KeyError, TypeError, ValueError, IndexError, AttributeError)


def _ensure_locks_dir(root: Path | None = None) -> Path:
    d = (Path(root) / LOCKS_DIR.name) if root is not None else Path(LOCKS_DIR)
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_json(path: Path, obj: object) -> None:
    """Atomically write JSON with indent=2."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, indent=2, ensure_ascii=False) + "\n"
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".tmp-", suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json_records(path: Path, what: str, convert) -> list:
    """Read a JSON list of records strictly: absent -> [], corrupt -> ValueError."""
    p = Path(path)
    if not p.exists():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"corrupt state file {p}: {exc}") from exc
    if not isinstance(raw, list):
        raise ValueError(
            f"corrupt state file {p}: expected a JSON list of {what}, got {type(raw).__name__}"
        )
    out: list = []
    for idx, rec in enumerate(raw):
        try:
            out.append(convert(rec))
        except _RECORD_ERRORS as exc:
            raise ValueError(
                f"corrupt state file {p}: record at index {idx} of {what} is not valid: {exc!r}"
            ) from exc
    return out


class RepoLock:
    """Exclusive advisory flock lock for one repository."""

    def __init__(self, repo: str, root: Path | None = None, blocking: bool = True):
        self.repo = repo
        locks_dir = _ensure_locks_dir(root)
        self.path = locks_dir / f"{repo}.lock"
        self.blocking = blocking
        self._fh = None

    def __enter__(self) -> "RepoLock":
        self._fh = open(self.path, "a", encoding="utf-8")
        flags = fcntl.LOCK_EX | (0 if self.blocking else fcntl.LOCK_NB)
        try:
            fcntl.flock(self._fh.fileno(), flags)
        except OSError as exc:
            self._fh.close()
            self._fh = None
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise BlockingIOError(
                    f"another worker already holds the lock for {self.repo}"
                ) from exc
            raise
        self._fh.write(f"{os.getpid()} {self.repo}\n")
        self._fh.flush()
        return self

    def __exit__(self, *exc) -> None:
        if self._fh is not None:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            self._fh.close()
            self._fh = None
        return None
