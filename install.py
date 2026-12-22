"""Building and installing an app's APK: the pre-flight and Done working.

Side-by-side flavours are the ground truth here: a debug copy installs as
`package + ".debug"` (registry.debug_package) and a release install replaces
the release package. Two flows use this module:

* `preflight` — before a probe session exists, build the working tree and
  install the debug copy, so the probe can never grade a stale APK. The
  returned build_sha (short HEAD, `+dirty` when the tree had uncommitted
  edits) is what the bundle records.
* `done_working` — the rail's one button: remove every installed `.debug`
  copy, then rebuild and install the release of every app, as one durable
  job record (`install.<id>.json`) written entry by entry.

A device that stops answering aborts the phase with a named note; device
loss is never read as "not installed". No code path here uninstalls a
release package.
"""
from __future__ import annotations

import dataclasses
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Sequence

import appstate
import registry
from device import DeviceError, Refusal
from proof import Step
from runner import GIT_TIMEOUT_S

INSTALLS_DIR: Path = appstate.FOREMAN_ROOT / "installs"

# The phases of a Done-working job, in order.
PHASES = ("remove", "install")


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _uid() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def apk_path(repo_path: Path, variant: str) -> Path:
    """Where Gradle puts the APK for `variant` ("debug" | "release")."""
    return (Path(repo_path) / "app" / "build" / "outputs" / "apk" / variant
            / f"app-{variant}.apk")


def build(repo_path: Path, variant: str, run) -> Step:
    """Run `:app:assemble<Variant>` through the injected runner.

    The runner is `runner.run_gradle` in production and in the tests, so the
    hard timeout and process-group kill that the hang incident bought cover
    builds too.
    """
    task = f":app:assemble{variant[:1].upper()}{variant[1:]}"
    return run([str(Path(repo_path) / "gradlew"), task], Path(repo_path))


def git_head(repo_path: Path) -> str:
    """Short HEAD; `+dirty` when the tree has uncommitted edits; "" on failure.

    A read-only git call, the same shape roam.py already makes: HEAD alone
    does not name the APK when the tree is dirty, and probes build the dirty
    tree on purpose.
    """
    head = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "--short", "HEAD"],
        capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
    if head.returncode != 0:
        return ""
    dirty = subprocess.run(["git", "-C", str(repo_path), "status", "--porcelain"],
                           capture_output=True, text=True,
                           timeout=GIT_TIMEOUT_S).stdout.strip()
    return head.stdout.strip() + ("+dirty" if dirty else "")


@dataclass(frozen=True)
class Preflight:
    ok: bool
    build_sha: str
    note: str


def preflight(repo_path: Path, pkg: str, device, run) -> Preflight:
    """Build the debug copy, install it, and hand back the built sha.

    Order matters: the APK is built from the tree, the sha is read from that
    same tree, and the install is of that APK. Any failure returns ok=False
    naming the step; nothing is installed.
    """
    step = build(repo_path, "debug", run)
    if step.exit_code != 0:
        return Preflight(False, "", f"build failed: {step.stdout[-300:]}")
    apk = apk_path(repo_path, "debug")
    if not apk.is_file():
        return Preflight(False, "", f"no APK at {apk}")
    sha = git_head(repo_path)
    # A probe grades a fresh copy: clear any debug copy already on the device
    # before installing, so app data and a stale APK cannot masquerade as the
    # build we just made. A missing copy is "not installed", not an error;
    # a refusal from the platform (or a vanished device) is.
    try:
        if device.installed(pkg):
            device.uninstall(pkg)
    except DeviceError as exc:
        try:
            device.run("get-state")
        except DeviceError:
            return Preflight(False, "", f"device lost: {exc}")
        return Preflight(False, "", f"uninstall failed: {exc}")
    try:
        device.install(apk)
    except DeviceError as exc:
        try:
            device.run("get-state")
        except DeviceError:
            return Preflight(False, "", f"device lost: {exc}")
        return Preflight(False, "", f"install failed: {exc}")
    return Preflight(True, sha, "")


@dataclass(frozen=True)
class Entry:
    app: str
    pkg: str
    action: str            # "remove-debug" | "install-release"
    result: str            # "ok" | "skipped" | "failed"
    note: str


@dataclass(frozen=True)
class Job:
    id: str
    status: str            # "running" | "passed" | "failed"
    phase: str             # "remove" | "install"
    note: str
    total: int             # entries a full run would write (2 per app)
    entries: tuple[Entry, ...]
    started: str
    finished: str


def _path(job_id: str) -> Path:
    return INSTALLS_DIR / f"{job_id}.json"


def save(job: Job) -> None:
    appstate.write_json(_path(job.id), dataclasses.asdict(job))


def load(job_id: str) -> Job:
    raw = appstate.read_json(_path(job_id), None, want=dict)
    if raw is None:
        raise ValueError(f"{_path(job_id)}: no such job")
    try:
        entries = tuple(Entry(**e) for e in raw.pop("entries", ()))
        return Job(entries=entries, **raw)
    except TypeError as exc:
        raise ValueError(f"{_path(job_id)}: malformed job ({exc})") from exc


def list_jobs() -> list[str]:
    if not INSTALLS_DIR.is_dir():
        return []
    return sorted(p.stem for p in INSTALLS_DIR.glob("[!.]*.json"))


def latest() -> Job | None:
    ids = list_jobs()
    return load(ids[-1]) if ids else None


def new_job(total: int) -> Job:
    """A running, `remove`-phase job with no entries, created and saved."""
    job = Job(id=f"install-{_uid()}", status="running", phase="remove",
              note="", total=total, entries=(), started=_stamp(), finished="")
    save(job)
    return job


def finish(job: Job, status: str, note: str = "") -> Job:
    out = dataclasses.replace(job, status=status, note=note,
                              finished=_stamp())
    save(out)
    return out


def done_working(job: Job, apps: Sequence[registry.App],
                 device_for: Callable[[str], object], run,
                 busy_reason: Callable[[str], str]) -> Job:
    """The whole ritual, synchronously. The server runs this on a thread.

    Every entry is saved as it completes, so a crashed job still reads
    honestly. A device that stops answering aborts the phase — device loss
    is never read as "not installed". A busy repo is a skip, not a failure:
    pressing the button again later is the retry.
    """
    def add(app: registry.App, pkg: str, action: str, result: str,
            note: str = "") -> None:
        nonlocal job
        job = dataclasses.replace(
            job, entries=job.entries + (Entry(app.name, pkg, action, result,
                                              note),))
        save(job)

    for phase in PHASES:
        job = dataclasses.replace(job, phase=phase)
        save(job)
        for app in apps:
            try:
                device = device_for(app.name)
                device.run("get-state")      # liveness: raises if adb is gone
            except (Refusal, DeviceError) as exc:
                return finish(job, "failed", f"device lost: {exc}")
            if phase == "remove":
                pkg = registry.debug_package(app.package)
                try:
                    present = device.installed(pkg)
                except DeviceError as exc:
                    return finish(job, "failed", f"device lost: {exc}")
                if not present:
                    add(app, pkg, "remove-debug", "skipped", "not installed")
                    continue
                try:
                    device.uninstall(pkg)
                    add(app, pkg, "remove-debug", "ok")
                except DeviceError as exc:
                    try:
                        device.run("get-state")
                    except DeviceError:
                        return finish(job, "failed", f"device lost: {exc}")
                    add(app, pkg, "remove-debug", "failed", str(exc)[:300])
            else:
                reason = busy_reason(app.name)
                if reason:
                    add(app, app.package, "install-release", "skipped",
                        f"repo busy: {reason}")
                    continue
                step = build(app.path, "release", run)
                if step.exit_code != 0:
                    add(app, app.package, "install-release", "failed",
                        f"build failed: {step.stdout[-300:]}")
                    continue
                apk = apk_path(app.path, "release")
                if not apk.is_file():
                    add(app, app.package, "install-release", "failed",
                        f"no APK at {apk}")
                    continue
                try:
                    device.install(apk)
                    add(app, app.package, "install-release", "ok")
                except DeviceError as exc:
                    try:
                        device.run("get-state")
                    except DeviceError:
                        return finish(job, "failed", f"device lost: {exc}")
                    add(app, app.package, "install-release", "failed",
                        str(exc)[:300])
    failed = any(e.result == "failed" for e in job.entries)
    return finish(job, "failed" if failed else "passed")


def job_block(job: Job) -> dict:
    """The overview's live line for a running job."""
    apps = job.total // 2
    action = "remove-debug" if job.phase == "remove" else "install-release"
    phase_done = sum(1 for e in job.entries if e.action == action)
    verb = "removing" if job.phase == "remove" else "installing"
    last = job.entries[-1].app if job.entries else ""
    return {"id": job.id, "phase": job.phase, "done": len(job.entries),
            "total": job.total, "line": f"{verb} {phase_done}/{apps}: {last}"}


def summary_of(job: Job) -> str:
    """The one line the rail shows after a job; "" while it is running."""
    if job.status == "running":
        return ""
    removed = sum(1 for e in job.entries
                  if e.action == "remove-debug" and e.result == "ok")
    installed = sum(1 for e in job.entries
                    if e.action == "install-release" and e.result == "ok")
    failed = sum(1 for e in job.entries if e.result == "failed")
    skipped = sum(1 for e in job.entries if e.result == "skipped")
    parts = [f"{removed} debug removed", f"{installed} releases installed"]
    if skipped:
        parts.append(f"{skipped} skipped")
    if failed:
        parts.append(f"{failed} failed — see installs/")
    if job.status == "failed" and job.note:
        parts.append(job.note[:120])
    return " · ".join(parts)


def reconcile_interrupted() -> int:
    """A `running` record at start-up is stale (its thread died): fail it."""
    repaired = 0
    for job_id in list_jobs():
        try:
            job = load(job_id)
        except ValueError:
            continue
        if job.status == "running":
            finish(job, "failed", "interrupted")
            repaired += 1
    return repaired
