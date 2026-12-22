"""Shared runtime context, locks, claim sets, and thread-safe indexed read caches.

Decouples `server.py`, `orchestrator.py`, and `routes_*.py` without module
host-binding or global re-exports.
"""
from __future__ import annotations

import os
import queue
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import appstate
import batch as batch_mod
import critique
import landing
import probe
import registry
import repair
import store
from bundle import BundleMeta, RunBundle, read_bundle, read_bundle_meta


def safe_child_path(base_dir: Path, *parts: str) -> Path | None:
    """Resolve `base_dir / parts...` strictly inside `base_dir`, or None."""
    if not parts:
        return None
    for part in parts:
        if (not isinstance(part, str)
                or part in ("", ".", "..")
                or ".." in part
                or "\x00" in part
                or "/" in part
                or "\\" in part):
            return None
    try:
        base = base_dir.resolve()
        candidate = base.joinpath(*parts).resolve()
        if candidate == base or not candidate.is_relative_to(base):
            return None
    except (OSError, ValueError):
        return None
    return candidate


def dispatch_route(req, ctx: "AppContext", path: str, exact: dict, patterns: tuple) -> bool:
    """Dispatch `path` via declarative exact and regex route tables."""
    handler = exact.get(path)
    if handler is not None:
        return handler(req, ctx)
    for regex, handler in patterns:
        match = regex.match(path)
        if match:
            return handler(req, ctx, match)
    return False


def _default_registry():
    return registry.load()


def _default_client():
    from opencode_client import Client, discover
    return Client(discover())


def _default_safe_client():
    import opencode_client
    try:
        return _default_client()
    except (opencode_client.ServiceUnavailable, opencode_client.ServiceError,
            OSError, ValueError):
        return None


def _default_prove_run(command, repo_path):
    from runner import run_gradle
    with landing.GRADLE_LOCK:
        return run_gradle(command, repo_path)


def _default_runs_dir() -> Path:
    return appstate.RUNS_DIR


def _default_now() -> str:
    return store.utc_stamp()


def _dir_json_signature(directory: Path) -> tuple | None:
    """Lightweight stat fingerprint for `*.json` files in `directory`."""
    try:
        if not directory.is_dir():
            return ()
        parts = []
        with os.scandir(directory) as it:
            entries = sorted(it, key=lambda e: e.name)
        for entry in entries:
            if not entry.name.endswith(".json"):
                continue
            if not entry.is_file(follow_symlinks=False):
                continue
            st = entry.stat(follow_symlinks=False)
            parts.append((entry.name, st.st_ino, st.st_size,
                          st.st_mtime_ns, st.st_ctime_ns))
        return tuple(parts)
    except OSError:
        return None


def _run_ids_in(runs_dir: Path) -> list[str]:
    if not runs_dir.is_dir():
        return []
    try:
        return sorted(p.name for p in runs_dir.iterdir() if p.is_dir())
    except OSError:
        return []


def _run_store_signature(runs_dir: Path, rids: list[str]) -> tuple | None:
    """Cheap change fingerprint for the run store; None if unreadable."""
    parts = []
    try:
        for rid in rids:
            root = runs_dir / rid
            st = root.stat()
            parts.append((rid, "", st.st_ino, st.st_size,
                          st.st_mtime_ns, st.st_ctime_ns))
            stack = [(root, "")]
            while stack:
                directory, rel = stack.pop()
                with os.scandir(directory) as it:
                    entries = sorted(it, key=lambda entry: entry.name)
                subdirs = []
                for entry in entries:
                    child = f"{rel}/{entry.name}" if rel else entry.name
                    if entry.is_dir(follow_symlinks=False):
                        subdirs.append((entry.path, child))
                        continue
                    st = entry.stat(follow_symlinks=False)
                    parts.append((rid, child, st.st_ino, st.st_size,
                                  st.st_mtime_ns, st.st_ctime_ns))
                stack.extend(reversed(subdirs))
        return tuple(parts)
    except OSError:
        return None


def _run_meta_signature(runs_dir: Path, rids: list[str]) -> tuple | None:
    """Cheap change fingerprint over `<rid>/meta.json` files only."""
    parts = []
    try:
        for rid in rids:
            meta_path = runs_dir / rid / "meta.json"
            try:
                st = meta_path.stat(follow_symlinks=False)
            except FileNotFoundError:
                parts.append((rid, None))
                continue
            parts.append((rid, st.st_ino, st.st_size,
                          st.st_mtime_ns, st.st_ctime_ns))
        return tuple(parts)
    except OSError:
        return None


@dataclass(frozen=True)
class BatchSnapshot:
    """Immutable indexed view of all readable batches."""
    batches: tuple[batch_mod.Batch, ...] = ()
    by_repo: dict[str, tuple[batch_mod.Batch, ...]] = field(default_factory=dict)
    last_gate_by_repo: dict[str, dict] = field(default_factory=dict)
    last_error_by_repo_task: dict[tuple[str, str], str] = field(default_factory=dict)
    exact_commit_task: dict[tuple[str, str], str] = field(default_factory=dict)
    proof_commits_asc: dict[str, tuple[tuple[str, str], ...]] = field(default_factory=dict)
    summary_matches_by_repo: dict[str, tuple[tuple[str, str, dict | None], ...]] = field(default_factory=dict)
    status_counts: dict[str, int] = field(default_factory=dict)


def _build_batch_snapshot(batches: list[batch_mod.Batch]) -> BatchSnapshot:
    by_repo_mut: dict[str, list[batch_mod.Batch]] = {}
    last_gate_by_repo: dict[str, dict] = {}
    best_error: dict[tuple[str, str], tuple[tuple[str, str], batch_mod.Entry]] = {}
    exact_commit_task: dict[tuple[str, str], str] = {}
    proof_commits_mut: dict[str, list[tuple[str, str]]] = {}
    status_counts: dict[str, int] = {}

    for b in batches:
        by_repo_mut.setdefault(b.repo, []).append(b)
        key = (b.started or "", b.id or "")
        for e in b.entries:
            status_counts[e.status] = status_counts.get(e.status, 0) + 1
            err_key = (b.repo, e.task_id)
            prev = best_error.get(err_key)
            if prev is None or key > prev[0]:
                best_error[err_key] = (key, e)
            proof = e.proof if isinstance(e.proof, dict) else {}
            commit = str(proof.get("commit") or "")
            if commit:
                exact_commit_task.setdefault((b.repo, commit), e.task_id)
                proof_commits_mut.setdefault(b.repo, []).append((commit, e.task_id))

    summary_matches_mut: dict[str, dict[str, tuple[str, dict | None]]] = {}
    for b in reversed(batches):
        if b.gate and b.repo not in last_gate_by_repo:
            last_gate_by_repo[b.repo] = {
                "passed": b.gate.get("passed"),
                "reason": b.gate.get("reason", ""),
            }
        matched = summary_matches_mut.setdefault(b.repo, {})
        for e in b.entries:
            proof = e.proof if isinstance(e.proof, dict) else {}
            commit = str(proof.get("commit") or "")
            if commit:
                matched.setdefault(commit, (e.task_id, b.gate))

    last_error_by_repo_task = {
        k: (entry.note or "" if entry.status == "failed" else "")
        for k, (_key, entry) in best_error.items()
    }
    return BatchSnapshot(
        batches=tuple(batches),
        by_repo={r: tuple(bs) for r, bs in by_repo_mut.items()},
        last_gate_by_repo=last_gate_by_repo,
        last_error_by_repo_task=last_error_by_repo_task,
        exact_commit_task=exact_commit_task,
        proof_commits_asc={r: tuple(items) for r, items in proof_commits_mut.items()},
        summary_matches_by_repo={
            r: tuple((commit, task_id, gate) for commit, (task_id, gate) in m.items())
            for r, m in summary_matches_mut.items()
        },
        status_counts=status_counts,
    )


class BatchIndex:
    """Thread-safe stat-keyed cache and lookup index over `batches/*.json`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._key: tuple | None = None
        self._generation = 0
        self._snapshot = BatchSnapshot()

    def invalidate(self) -> None:
        with self._lock:
            self._key = None
            self._generation += 1
            self._snapshot = BatchSnapshot()

    def snapshot(self) -> BatchSnapshot:
        batch_dir = batch_mod.BATCH_DIR
        loader = batch_mod.load
        signature = _dir_json_signature(batch_dir)
        key = None if signature is None else (str(batch_dir), signature, id(loader))
        with self._lock:
            if key is not None and self._key == key:
                return self._snapshot
            gen = self._generation
        batches: list[batch_mod.Batch] = []
        if signature:
            for item in signature:
                bid = item[0][:-5]  # strip ".json"
                try:
                    batches.append(loader(bid))
                except ValueError:
                    continue
        snap = _build_batch_snapshot(batches)
        if key is not None:
            with self._lock:
                if self._generation == gen:
                    self._key = key
                    self._snapshot = snap
        return snap

    def all_batches(self) -> tuple[batch_mod.Batch, ...]:
        return self.snapshot().batches

    def for_repo(self, repo: str) -> tuple[batch_mod.Batch, ...]:
        return self.snapshot().by_repo.get(repo, ())

    def last_gate_for(self, repo: str) -> dict | None:
        gate = self.snapshot().last_gate_by_repo.get(repo)
        return None if gate is None else dict(gate)

    def task_last_error(self, repo: str, task_id: str) -> str:
        return self.snapshot().last_error_by_repo_task.get((repo, task_id), "")

    def task_for_sha(self, repo: str, sha: str) -> str:
        if not sha:
            return ""
        snap = self.snapshot()
        exact = snap.exact_commit_task.get((repo, sha))
        if exact:
            return exact
        for commit, task_id in snap.proof_commits_asc.get(repo, ()):
            if commit.startswith(sha) or sha.startswith(commit):
                return task_id
        return ""

    def summary_matches_for(self, repo: str) -> tuple[tuple[str, str, dict | None], ...]:
        return self.snapshot().summary_matches_by_repo.get(repo, ())

    def status_counts(self) -> dict[str, int]:
        return dict(self.snapshot().status_counts)


class BundleIndex:
    """Thread-safe stat-keyed cache for run bundles and bundle metadata."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._bundles_key: tuple | None = None
        self._bundles_value: tuple[tuple[str, RunBundle], ...] = ()
        self._bundles_gen = 0
        self._meta_key: tuple | None = None
        self._meta_value: tuple[tuple[str, BundleMeta], ...] = ()
        self._meta_gen = 0

    def invalidate(self) -> None:
        with self._lock:
            self._bundles_key = None
            self._bundles_value = ()
            self._bundles_gen += 1
            self._meta_key = None
            self._meta_value = ()
            self._meta_gen += 1

    def run_ids(self, runs_dir: Path) -> list[str]:
        return _run_ids_in(runs_dir)

    def all_bundles(
        self,
        runs_dir: Path,
        reader: Callable[[Path], RunBundle] = read_bundle,
    ) -> list[tuple[str, RunBundle]]:
        rids = _run_ids_in(runs_dir)
        signature = _run_store_signature(runs_dir, rids)
        key = None if signature is None else (str(runs_dir), tuple(rids), signature, id(reader))
        with self._lock:
            if key is not None and self._bundles_key == key:
                return list(self._bundles_value)
            gen = self._bundles_gen
        out: list[tuple[str, RunBundle]] = []
        for rid in rids:
            try:
                out.append((rid, reader(runs_dir / rid)))
            except (ValueError, OSError):
                continue
        if key is not None:
            with self._lock:
                if self._bundles_gen == gen:
                    self._bundles_key = key
                    self._bundles_value = tuple(out)
        return out

    def all_metas(
        self,
        runs_dir: Path,
        meta_reader: Callable[[Path], BundleMeta] = read_bundle_meta,
    ) -> list[tuple[str, BundleMeta]]:
        rids = _run_ids_in(runs_dir)
        signature = _run_meta_signature(runs_dir, rids)
        key = None if signature is None else (str(runs_dir), tuple(rids), signature, id(meta_reader))
        with self._lock:
            if key is not None and self._meta_key == key:
                return list(self._meta_value)
            gen = self._meta_gen
        out: list[tuple[str, BundleMeta]] = []
        for rid in rids:
            try:
                out.append((rid, meta_reader(runs_dir / rid)))
            except (ValueError, OSError):
                continue
        if key is not None:
            with self._lock:
                if self._meta_gen == gen:
                    self._meta_key = key
                    self._meta_value = tuple(out)
        return out

    def _newest_valid_bundle(
        self,
        app: str,
        candidates: list[tuple[str, str]],
        runs_dir: Path,
        reader: Callable[[Path], RunBundle],
    ) -> tuple[str, RunBundle] | None:
        for _started, rid in sorted(candidates, reverse=True):
            try:
                b = reader(runs_dir / rid)
            except (ValueError, OSError):
                continue
            if b.meta.app == app:
                return rid, b
        return None

    def latest_bundle(
        self,
        repo: str,
        runs_dir: Path,
        reader: Callable[[Path], RunBundle] = read_bundle,
        meta_reader: Callable[[Path], BundleMeta] = read_bundle_meta,
    ) -> tuple[str, RunBundle] | None:
        candidates = [
            (meta.started, rid)
            for rid, meta in self.all_metas(runs_dir, meta_reader=meta_reader)
            if meta.app == repo
        ]
        return self._newest_valid_bundle(repo, candidates, runs_dir, reader)

    def latest_bundles(
        self,
        runs_dir: Path,
        reader: Callable[[Path], RunBundle] = read_bundle,
        meta_reader: Callable[[Path], BundleMeta] = read_bundle_meta,
    ) -> dict[str, tuple[str, RunBundle]]:
        by_app: dict[str, list[tuple[str, str]]] = {}
        for rid, meta in self.all_metas(runs_dir, meta_reader=meta_reader):
            by_app.setdefault(meta.app, []).append((meta.started, rid))
        out: dict[str, tuple[str, RunBundle]] = {}
        for app, candidates in by_app.items():
            found = self._newest_valid_bundle(app, candidates, runs_dir, reader)
            if found is not None:
                out[app] = found
        return out

    def previous_bundle(
        self,
        rid: str,
        runs_dir: Path,
        reader: Callable[[Path], RunBundle] = read_bundle,
        meta_reader: Callable[[Path], BundleMeta] = read_bundle_meta,
    ) -> RunBundle | None:
        """Previous readable bundle of the same app using metadata-only scan."""
        try:
            cur_meta = meta_reader(runs_dir / rid)
        except (ValueError, OSError):
            return None
        cur_key = (cur_meta.started, rid)
        candidates = [
            (meta.started, other_rid)
            for other_rid, meta in self.all_metas(runs_dir, meta_reader=meta_reader)
            if other_rid != rid
            and meta.app == cur_meta.app
            and (meta.started, other_rid) < cur_key
        ]
        found = self._newest_valid_bundle(cur_meta.app, candidates, runs_dir, reader)
        return None if found is None else found[1]


@dataclass
class AppContext:
    """Explicit runtime dependencies, locks, claim sets, and caches."""

    # Shared locks
    dispatch_lock: threading.Lock = field(default_factory=threading.Lock)
    proposals_lock: threading.Lock = field(default_factory=threading.Lock)
    probe_lock: threading.Lock = field(default_factory=threading.Lock)
    device_lock: threading.Lock = field(default_factory=threading.Lock)
    critique_review_lock: threading.Lock = field(default_factory=threading.Lock)
    auto_answer_lock: threading.Lock = field(default_factory=threading.Lock)
    prove_lock: threading.Lock = field(default_factory=threading.Lock)
    summary_lock: threading.Lock = field(default_factory=threading.Lock)
    model_lock: threading.Lock = field(default_factory=threading.Lock)
    cache_lock: threading.Lock = field(default_factory=threading.Lock)
    repo_worker_locks_guard: threading.Lock = field(default_factory=threading.Lock)

    # Shared claim sets, maps, and queues
    install_job: dict[str, str] = field(default_factory=lambda: {"id": ""})
    active_probe_serials: dict[str, str] = field(default_factory=dict)
    hand_prove_waiting: set[str] = field(default_factory=set)
    autoland_waiting: set[str] = field(default_factory=set)
    repair_starting: set[str] = field(default_factory=set)
    hunt_starting: set[str] = field(default_factory=set)
    critique_starting: set[str] = field(default_factory=set)
    dispatch_starting: set[str] = field(default_factory=set)
    landing: set[str] = field(default_factory=set)
    critique_review_active: set[str] = field(default_factory=set)
    auto_answer_active: set[tuple[str, str]] = field(default_factory=set)
    prove_queue: queue.Queue = field(default_factory=queue.Queue)
    prove_queued: set = field(default_factory=set)
    prove_repos: dict = field(default_factory=dict)
    repo_worker_locks: dict[str, threading.Lock] = field(default_factory=dict)
    probe_serial: str = ""
    last_free_pool_sync: float = 0.0

    # Indexed caches and locked TTL/warning state
    batch_index: BatchIndex = field(default_factory=BatchIndex)
    bundle_index: BundleIndex = field(default_factory=BundleIndex)
    device_cache: dict[str, Any] = field(default_factory=lambda: {"at": 0.0, "value": False, "gen": 0})
    pending_cache: dict[str, Any] = field(default_factory=lambda: {"at": 0.0, "value": 0, "gen": 0})
    bad_critiques_warned: set[str] = field(default_factory=set)
    bad_probes_warned: set[str] = field(default_factory=set)
    bad_repairs_warned: set[str] = field(default_factory=set)

    # Provider callbacks
    registry_fn: Callable = _default_registry
    client_fn: Callable = _default_client
    safe_client_fn: Callable = _default_safe_client
    prove_run_fn: Callable = _default_prove_run
    latest_bundle_fn: Callable | None = None
    now_fn: Callable[[], str] = _default_now
    app_root_fn: Callable[[str], Path] | None = None
    runs_dir_fn: Callable[[], Path] = _default_runs_dir
    probe_preflight_fn: Callable | None = None
    ensure_service_fn: Callable[[], bool] | None = None
    web_url_fn: Callable[[], str] | None = None
    service_up_fn: Callable[[], bool] | None = None
    device_for_fn: Callable | None = None
    ensure_probe_emulator_fn: Callable | None = None
    read_bundle_fn: Callable[[Path], RunBundle] = read_bundle
    read_bundle_meta_fn: Callable[[Path], BundleMeta] = read_bundle_meta
    plans_pseudo_apps: dict[str, Path] | None = None

    def app_root(self, repo: str) -> Path:
        if self.app_root_fn is not None:
            return self.app_root_fn(repo)
        return self.registry_fn().path(repo)

    def runs_dir(self) -> Path:
        return self.runs_dir_fn()

    def run_ids(self) -> list[str]:
        return self.bundle_index.run_ids(self.runs_dir())

    def bundles(self, reader: Callable[[Path], RunBundle] | None = None) -> list[tuple[str, RunBundle]]:
        return self.bundle_index.all_bundles(self.runs_dir(), reader=reader or self.read_bundle_fn)

    def latest_bundle(self, repo: str) -> tuple[str, RunBundle] | None:
        if self.latest_bundle_fn is not None:
            return self.latest_bundle_fn(repo)
        return self.bundle_index.latest_bundle(
            repo,
            self.runs_dir(),
            reader=self.read_bundle_fn,
            meta_reader=self.read_bundle_meta_fn,
        )

    def latest_bundles(self) -> dict[str, tuple[str, RunBundle]] | None:
        if self.latest_bundle_fn is not None:
            scan_all = getattr(self.latest_bundle_fn, "all_bundles", None)
            return scan_all() if callable(scan_all) else None
        return self.bundle_index.latest_bundles(
            self.runs_dir(),
            reader=self.read_bundle_fn,
            meta_reader=self.read_bundle_meta_fn,
        )

    def previous_bundle(
        self,
        rid: str,
        reader: Callable[[Path], RunBundle] | None = None,
        meta_reader: Callable[[Path], BundleMeta] | None = None,
    ) -> RunBundle | None:
        return self.bundle_index.previous_bundle(
            rid,
            self.runs_dir(),
            reader=reader or self.read_bundle_fn,
            meta_reader=meta_reader or self.read_bundle_meta_fn,
        )

    def _warn_once(self, warned: set[str], label: str, bad_ids) -> None:
        fresh: list[str] = []
        with self.cache_lock:
            for item_id in bad_ids:
                if item_id not in warned:
                    warned.add(item_id)
                    fresh.append(item_id)
        for item_id in fresh:
            print(f"foreman: skipping unreadable {label} {item_id}", file=sys.stderr)

    def critiques_or_warn(self) -> list:
        good, bad = critique.load_all()
        self._warn_once(self.bad_critiques_warned, "critique", bad)
        return good

    def probes_or_warn(self) -> list:
        good, bad = probe.load_all()
        self._warn_once(self.bad_probes_warned, "probe", bad)
        return good

    def repairs_or_warn(self) -> list:
        good, bad = repair.load_all()
        self._warn_once(self.bad_repairs_warned, "repair", bad)
        return good

    def invalidate_pending_cache(self) -> None:
        with self.cache_lock:
            self.pending_cache["at"] = 0.0
            self.pending_cache["value"] = 0
            self.pending_cache["gen"] = int(self.pending_cache.get("gen", 0)) + 1

    def cached_pending_count(self, compute_fn: Callable[[], int], ttl: float = 10.0) -> int:
        now = time.time()
        with self.cache_lock:
            at = float(self.pending_cache.get("at", 0.0))
            if at > 0.0 and now - at <= ttl:
                return int(self.pending_cache.get("value", 0))
            gen = int(self.pending_cache.get("gen", 0))
        value = int(compute_fn())
        with self.cache_lock:
            if int(self.pending_cache.get("gen", 0)) == gen:
                self.pending_cache["at"] = now
                self.pending_cache["value"] = value
        return value

    def invalidate_device_cache(self) -> None:
        with self.cache_lock:
            self.device_cache["at"] = 0.0
            self.device_cache["value"] = False
            self.device_cache["gen"] = int(self.device_cache.get("gen", 0)) + 1

    def cached_device_connected(self, compute_fn: Callable[[], bool], ttl: float = 5.0) -> bool:
        now = time.time()
        with self.cache_lock:
            at = float(self.device_cache.get("at", 0.0))
            if at > 0.0 and now - at <= ttl:
                return bool(self.device_cache.get("value", False))
            gen = int(self.device_cache.get("gen", 0))
        value = bool(compute_fn())
        with self.cache_lock:
            if int(self.device_cache.get("gen", 0)) == gen:
                self.device_cache["at"] = now
                self.device_cache["value"] = value
        return value
