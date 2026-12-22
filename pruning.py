"""Automated retention and pruning for Foreman's append-only artifact directories.

Prevents unbounded disk and state growth ("Trash Mountain") across `runs/`,
`probes/`, `critiques/`, `critique_reviews/`, `landings/`, `reviews/`,
`batches/`, `repairs/`, `usage/`, `factory_runs/`, and `auto_answers/`.

Safety guarantees:
- Never touches target app repositories.
- Never removes hidden/dot files or underscore-prefixed metadata files (`_resets.json`, etc.).
- Never removes JSON records whose `status` is active (`running`, `parked`, `queued`, `resolving`).
- Always keeps at least `keep_latest` newest entries per directory AND everything newer than `max_age_days`.
"""
from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import appstate

DEFAULT_MAX_AGE_DAYS = 14
DEFAULT_KEEP_LATEST = 25
DEFAULT_KEEP_RUNS = 30

_ACTIVE_STATUSES = frozenset({"running", "parked", "queued", "resolving"})

_JSON_ARTIFACT_DIRS = (
    "probes",
    "critiques",
    "critique_reviews",
    "landings",
    "reviews",
    "batches",
    "repairs",
    "usage",
    "factory_runs",
    "auto_answers",
)


@dataclass(frozen=True)
class PruneReport:
    removed_files: int
    removed_dirs: int
    bytes_freed: int
    by_dir: dict[str, int]


def _dir_size(path: Path) -> int:
    total = 0
    try:
        for p in path.rglob("*"):
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _is_active_json(path: Path) -> bool:
    if path.suffix != ".json":
        return False
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if isinstance(raw, dict):
        status = str(raw.get("status") or "").strip().lower()
        if status in _ACTIVE_STATUSES:
            return True
        entries = raw.get("entries")
        if isinstance(entries, list):
            for item in entries:
                if isinstance(item, dict):
                    est = str(item.get("status") or "").strip().lower()
                    if est in _ACTIVE_STATUSES:
                        return True
    return False


def _prune_json_dir(
    directory: Path,
    *,
    cutoff_ts: float,
    keep_latest: int,
    dry_run: bool,
) -> tuple[int, int]:
    if not directory.is_dir():
        return 0, 0
    entries: list[tuple[float, Path]] = []
    for p in directory.iterdir():
        if not p.is_file():
            continue
        if p.name.startswith(".") or p.name.startswith("_"):
            continue
        try:
            mt = p.stat().st_mtime
        except OSError:
            continue
        entries.append((mt, p))
    entries.sort(key=lambda x: x[0], reverse=True)

    removed = 0
    freed = 0
    for idx, (mt, p) in enumerate(entries):
        if idx < keep_latest or mt >= cutoff_ts:
            continue
        if _is_active_json(p):
            continue
        try:
            sz = p.stat().st_size
        except OSError:
            sz = 0
        if not dry_run:
            try:
                p.unlink()
            except OSError:
                continue
        removed += 1
        freed += sz
    return removed, freed


def _prune_runs_dir(
    runs_dir: Path,
    *,
    cutoff_ts: float,
    keep_runs: int,
    dry_run: bool,
) -> tuple[int, int]:
    if not runs_dir.is_dir():
        return 0, 0
    entries: list[tuple[float, Path]] = []
    for p in runs_dir.iterdir():
        if not p.is_dir() or p.name.startswith(".") or p.name.startswith("_"):
            continue
        try:
            mt = p.stat().st_mtime
        except OSError:
            continue
        entries.append((mt, p))
    entries.sort(key=lambda x: x[0], reverse=True)

    removed = 0
    freed = 0
    for idx, (mt, p) in enumerate(entries):
        if idx < keep_runs or mt >= cutoff_ts:
            continue
        sz = _dir_size(p)
        if not dry_run:
            try:
                shutil.rmtree(p)
            except OSError:
                continue
        removed += 1
        freed += sz
    return removed, freed


def prune_artifacts(
    root: Path | None = None,
    *,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    keep_latest: int = DEFAULT_KEEP_LATEST,
    keep_runs: int = DEFAULT_KEEP_RUNS,
    dry_run: bool = False,
    now: datetime | None = None,
) -> PruneReport:
    """Prune stale Foreman artifact files and run bundles under `root`."""
    base = Path(root) if root is not None else appstate.data_dir()
    when = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff_ts = (when - timedelta(days=max(1, int(max_age_days)))).timestamp()

    total_files = 0
    total_dirs = 0
    total_bytes = 0
    by_dir: dict[str, int] = {}

    for name in _JSON_ARTIFACT_DIRS:
        cnt, freed = _prune_json_dir(
            base / name,
            cutoff_ts=cutoff_ts,
            keep_latest=max(1, int(keep_latest)),
            dry_run=dry_run,
        )
        if cnt:
            by_dir[name] = cnt
            total_files += cnt
            total_bytes += freed

    runs_cnt, runs_freed = _prune_runs_dir(
        base / "runs",
        cutoff_ts=cutoff_ts,
        keep_runs=max(1, int(keep_runs)),
        dry_run=dry_run,
    )
    if runs_cnt:
        by_dir["runs"] = runs_cnt
        total_dirs += runs_cnt
        total_bytes += runs_freed

    return PruneReport(
        removed_files=total_files,
        removed_dirs=total_dirs,
        bytes_freed=total_bytes,
        by_dir=by_dir,
    )
