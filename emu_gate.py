"""Tier 3 blind targeted TT9 emulator gate for auto-landing.

Strictly binds to `emulator.EMU_SERIAL` ("emulator-5554") under `EMU_LOCK` --
never touching a physical handset serial from `foreman.json`. Separates
infrastructure faults (`infra_failed`: emulator boot/sanity, adb disconnect,
OpenCode outage/timeout) from app/code defects (`failed`: debug assemble error
or `checker.py` contract violations) so an AVD hiccup never burns a branch's
self-repair budget.
"""
from __future__ import annotations

import fcntl
import os
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Sequence

import appstate
import checker
import emulator
import feature_map
import install
import registry
import significance
from checker import CheckReport
from device import DeviceError, Refusal, connect
from opencode_client import ServiceError, ServiceUnavailable, idle_state
import usage

EMU_LOCK = threading.Lock()
_SERIAL_LOCKS_GUARD = threading.Lock()
_SERIAL_LOCKS: dict[str, threading.Lock] = {}
_SERIAL_OWNERS: dict[str, str] = {}
_LOCK_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]")
AUTOLAND_WALK_TIMEOUT_S = 600.0
INTERNAL_LEASE_PREFIXES = ("emu_gate:", "clean:")
INTERNAL_WAIT_TIMEOUT_S = AUTOLAND_WALK_TIMEOUT_S + 300.0
CLEAN_WAIT_TIMEOUT_S = 10.0
_INTERNAL_WAIT_POLL_S = 0.1
_XML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


def _safe_serial(serial: str) -> str:
    return _LOCK_NAME_RE.sub("_", (serial or emulator.EMU_SERIAL).strip()).strip(".") or "default"


def _proc_lock_for(serial: str) -> threading.Lock:
    if serial == emulator.EMU_SERIAL:
        return EMU_LOCK
    with _SERIAL_LOCKS_GUARD:
        lock = _SERIAL_LOCKS.get(serial)
        if lock is None:
            lock = threading.Lock()
            _SERIAL_LOCKS[serial] = lock
        return lock


def _lease_paths(serial: str) -> tuple[Path, Path]:
    safe = _safe_serial(serial)
    return (
        appstate.data_path("locks", f"emu-{safe}.lock"),
        appstate.data_path("locks", f"emu-{safe}.json"),
    )


def _is_internal_owner(owner: str) -> bool:
    return owner.startswith(INTERNAL_LEASE_PREFIXES)


def _read_lease_meta(meta_path: Path) -> tuple[str, str]:
    try:
        raw = appstate.read_json(meta_path, None, want=dict)
    except (OSError, ValueError):
        return "", ""
    if not raw:
        return "", ""
    owner = str(raw.get("owner") or "").strip()
    pid = raw.get("pid")
    if owner and isinstance(pid, int) and pid > 0:
        return owner, f"{owner} (pid {pid})"
    if owner:
        return owner, owner
    if isinstance(pid, int) and pid > 0:
        return "", f"pid {pid}"
    return "", ""


def _read_lease_detail(meta_path: Path) -> str:
    return _read_lease_meta(meta_path)[1]


def _active_probe_owner(serial: str) -> str | None:
    import probe as probe_mod
    reg = None
    for p in probe_mod.load_all()[0]:
        if p.status not in ("running", "parked"):
            continue
        p_serial = getattr(p, "serial", "") or ""
        if not p_serial:
            if reg is None:
                try:
                    reg = registry.load()
                except (OSError, ValueError):
                    reg = False
            if reg:
                p_serial = probe_mod.serial_for(p.app, reg)
            else:
                p_serial = probe_mod.DEFAULT_SERIAL
        if p_serial == serial:
            return f"active probe {p.id} ({p.app}, {p.status})"
    return None


def emulator_busy(serial: str | None = None) -> str | None:
    """Return a blocker description if `serial` is locked or actively probed, else None."""
    target = (serial or emulator.EMU_SERIAL).strip() or emulator.EMU_SERIAL
    proc_lock = _proc_lock_for(target)
    lock_path, meta_path = _lease_paths(target)
    with _SERIAL_LOCKS_GUARD:
        locked_in_proc = proc_lock.locked()
        owner_hint = _SERIAL_OWNERS.get(target)
    if locked_in_proc:
        if owner_hint:
            meta_owner, meta_detail = _read_lease_meta(meta_path)
            if meta_owner == owner_hint and meta_detail:
                return meta_detail
            return f"{owner_hint} (pid {os.getpid()})"
        detail = _read_lease_detail(meta_path)
        return detail or f"{target} is locked in-process"
    if lock_path.exists():
        try:
            with open(lock_path, "a+", encoding="utf-8") as fh:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    detail = _read_lease_detail(meta_path)
                    return detail or f"{target} is locked by another process"
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
    return _active_probe_owner(target)


@contextmanager
def acquire_emulator_lease(
    serial: str,
    owner: str,
    *,
    blocking: bool = False,
    wait_for_internal: bool = False,
    wait_timeout_s: float | None = None,
):
    """Acquire process-local + cross-process flock lease and write lease metadata JSON."""
    target = (serial or emulator.EMU_SERIAL).strip() or emulator.EMU_SERIAL
    proc_lock = _proc_lock_for(target)
    lock_path, meta_path = _lease_paths(target)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    effective_timeout = INTERNAL_WAIT_TIMEOUT_S if wait_timeout_s is None else float(wait_timeout_s)
    deadline = time.monotonic() + max(0.0, effective_timeout)

    while True:
        if not blocking:
            probe_owner = _active_probe_owner(target)
            if probe_owner:
                raise BlockingIOError(f"{target} is busy: {probe_owner}")
            with _SERIAL_LOCKS_GUARD:
                acquired_proc = proc_lock.acquire(blocking=False)
                if acquired_proc:
                    _SERIAL_OWNERS[target] = str(owner)
                    owner_hint = str(owner)
                else:
                    owner_hint = _SERIAL_OWNERS.get(target)
            if not acquired_proc:
                if owner_hint:
                    meta_owner, meta_detail = _read_lease_meta(meta_path)
                    holder_owner = owner_hint
                    holder_detail = (
                        meta_detail
                        if meta_owner == owner_hint and meta_detail
                        else f"{owner_hint} (pid {os.getpid()})"
                    )
                else:
                    holder_owner = ""
                    holder_detail = ""
                if wait_for_internal and _is_internal_owner(holder_owner):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise BlockingIOError(f"{target} timed out waiting for {holder_detail}")
                    time.sleep(min(_INTERNAL_WAIT_POLL_S, remaining))
                    continue
                suffix = f" ({holder_detail})" if holder_detail else ""
                raise BlockingIOError(f"{target} is locked in-process{suffix}")
        else:
            proc_lock.acquire(blocking=True)
            with _SERIAL_LOCKS_GUARD:
                _SERIAL_OWNERS[target] = str(owner)

        fh = None
        acquired_flock = False
        retry_for_probe = False
        retry_reason: str | None = None
        try:
            fh = open(lock_path, "a+", encoding="utf-8")
            flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                fcntl.flock(fh.fileno(), flags)
                acquired_flock = True
            except BlockingIOError as exc:
                meta_owner, meta_detail = _read_lease_meta(meta_path)
                detail = meta_detail or meta_owner
                if wait_for_internal and not blocking and _is_internal_owner(meta_owner):
                    retry_reason = detail
                else:
                    msg = f"{target} is locked by another process"
                    if detail:
                        msg += f" ({detail})"
                    raise BlockingIOError(msg) from exc

            if acquired_flock:
                probe_owner = _active_probe_owner(target)
                if probe_owner:
                    if not blocking:
                        raise BlockingIOError(f"{target} is busy: {probe_owner}")
                    retry_for_probe = True
                else:
                    meta = {
                        "serial": target,
                        "owner": str(owner),
                        "pid": os.getpid(),
                        "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }
                    appstate.write_json(meta_path, meta)
                    try:
                        yield meta
                    finally:
                        try:
                            meta_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                    return
        finally:
            if acquired_flock and fh is not None:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
            with _SERIAL_LOCKS_GUARD:
                _SERIAL_OWNERS.pop(target, None)
                proc_lock.release()

        if retry_for_probe:
            time.sleep(0.5)
        elif retry_reason is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BlockingIOError(f"{target} timed out waiting for {retry_reason}")
            time.sleep(min(_INTERNAL_WAIT_POLL_S, remaining))


@dataclass(frozen=True)
class EmuOutcome:
    status: str                  # "passed" | "failed" | "infra_failed"
    bundle: str
    report: CheckReport | None
    note: str


def _uid() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _manifest_declares_manage_storage(repo_path: Path) -> bool:
    main_dir = Path(repo_path) / "app" / "src" / "main"
    if not main_dir.is_dir():
        return False
    for mf in main_dir.rglob("*AndroidManifest.xml"):
        try:
            raw = mf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        cleaned = _XML_COMMENT_RE.sub("", raw)
        if "android.permission.MANAGE_EXTERNAL_STORAGE" in cleaned:
            return True
    return False


def install_for_walk(
    repo_path: Path,
    debug_pkg: str,
    dev,
    run,
    *,
    grant_permissions: bool,
) -> install.Preflight:
    """Build `:app:assembleDebug` and install onto `emulator-5554`.

    Notes starting with `build failed:` or `no APK at` denote code/build
    failures; notes starting with `device error:` denote infrastructure loss.
    """
    repo_path = Path(repo_path)
    step = install.build(repo_path, "debug", run)
    if step.exit_code != 0:
        return install.Preflight(False, "", f"build failed: {(step.stdout or '')[-300:]}")
    apk = install.apk_path(repo_path, "debug")
    if not apk.is_file():
        return install.Preflight(False, "", f"no APK at {apk}")
    sha = install.git_head(repo_path)
    try:
        if dev.installed(debug_pkg):
            dev.uninstall(debug_pkg)
        if grant_permissions:
            dev.run("install", "-r", "-g", str(apk), timeout=300)
            if _manifest_declares_manage_storage(repo_path):
                dev.run("shell", "appops", "set", debug_pkg, "MANAGE_EXTERNAL_STORAGE", "allow")
        else:
            dev.install(apk)
    except (DeviceError, Refusal) as exc:
        return install.Preflight(False, "", f"device error: {exc}")
    return install.Preflight(True, sha, "")


def walk_brief(
    app: str,
    serial: str,
    out_dir: Path,
    app_path: Path,
    debug_pkg: str,
    build_sha: str,
    commits: Sequence[dict],
    task_summaries: Sequence[str],
    files_changed: Sequence[str],
    *,
    ungranted_first: bool = False,
) -> str:
    """Blind explorer brief: carries intent and changed paths, never builder prose."""
    adb = appstate.ADB_DEFAULT
    out = str(out_dir)
    subject_lines = "\n".join(f"  - {c.get('sha', '')}: {c.get('subject', '')}" for c in commits) or "  - (none)"
    task_lines = "\n".join(f"  - {s}" for s in task_summaries) or "  - (derive from commit subjects and files)"
    file_lines = "\n".join(f"  - {f}" for f in files_changed) or "  - (app entry screen)"
    keycode_line = ", ".join(f"{k}={v}" for k, v in sorted(emulator.KEYCODES.items()))

    perm_section = ""
    if ungranted_first:
        perm_section = f"""
Permission-flow requirement (this branch touched permission/manifest files):
* The app was installed UNGRANTED on purpose so you can verify its initial
  permission prompt or in-app permission gate first.
* Capture `0001-<label>` in that initial ungranted state (`xml/` + `shots/`).
* Afterwards, you MAY grant permissions ONLY to `{debug_pkg}` via
  `{adb} -s {serial} shell pm grant {debug_pkg} <permission>` or
  `{adb} -s {serial} shell appops set {debug_pkg} MANAGE_EXTERNAL_STORAGE allow`
  so you can enter and verify the main app screens on `0002-...` onward.
"""

    fmap = feature_map.context_for(app, Path(app_path))
    fmap_section = f"\nApp Feature Map (known screens & keys):\n{fmap}\n" if fmap else ""
    walkctl = Path(__file__).resolve().parent / "walkctl.py"
    return f"""You are running an independent Tier 3 keypad verification walk on the {app}
Android app (debug package `{debug_pkg}`) on emulator `{serial}` (640x960 @ 320 dpi,
Traditional-T9 IME active).

Foreman just built and installed `{debug_pkg}` at commit `{build_sha}`.
You have NOT been shown the builder's claims. Verify the actual running app.

Commits under verification:
{subject_lines}

Intended task / feature behaviour:
{task_lines}

Files changed on this branch:
{file_lines}
{fmap_section}{perm_section}
Use Foreman's keypad-only walk driver (`python3 {walkctl}`) — it sends hardware
keycodes, prints a compact ~15-line screen summary (avoiding huge XML dumps),
and writes `{out}/shots/`, `{out}/xml/`, `keys.ndjson`, `notes.json`, `meta.json`,
and `logcat.txt` automatically:

1. Start and launch the app:
   `python3 {walkctl} init --out {out} --app {app} --pkg {debug_pkg} --sha {build_sha} --serial {serial} --adb {adb}`
2. Drive the app with hardware keys ONLY (`up`, `down`, `left`, `right`, `ok`, `back`, `call`, `star`, `hash`, `0`..`9`, `space`, `del`):
   `python3 {walkctl} press --out {out} down ok`
   (Or inspect without pressing: `python3 {walkctl} read --out {out}`)
3. Capture 6 to 12 focused states covering the launch screen and changed flows (add `--dark` only if theme/colour files changed):
   `python3 {walkctl} capture --out {out} <short-label> --note "<one concise sentence>"`
4. Finalise the bundle and stop (target < 4 minutes; hard timeout is 10 minutes):
   `python3 {walkctl} finish --out {out}`

Rules, all binding:
* Target ONLY `{serial}`. Never use touch/tap/swipe, never edit any repository
  file in `{app_path}`, never change IME or display geometry, and never uninstall packages.
* App source at `{app_path}` is read-only for checking routes or key maps.
* If any touched screen has a text field, focus it, type digits via `walkctl press`,
  verify `down` leaves the field cleanly and `back` behaves per contract.
* Do NOT manually edit `keys.ndjson`, `routes.json`, `route-map.json`, or `meta.json` —
  `walkctl` writes them deterministically.
* Do not ask questions; nobody can answer during automated verification. Stop once `walkctl finish` succeeds.
"""


def _default_connect(serial: str):
    return connect(Path(appstate.ADB_DEFAULT), serial)


def _default_boot(serial: str) -> None:
    emulator.boot_emulator(adb_path=appstate.ADB_DEFAULT, serial=serial)


def _default_prepare(serial: str):
    return emulator.prepare(adb_path=appstate.ADB_DEFAULT, serial=serial)


def run_emu_gate(
    repo: str,
    repo_path: Path,
    release_pkg: str,
    client,
    model: dict | None,
    run,
    *,
    commits: Sequence[dict],
    task_summaries: Sequence[str],
    files_changed: Sequence[str],
    runs_dir: Path | None = None,
    connect_fn: Callable | None = None,
    boot_fn: Callable | None = None,
    prepare_fn: Callable | None = None,
    sanity_fn: Callable | None = None,
    poll_interval_s: float = 2.0,
    timeout_s: float = AUTOLAND_WALK_TIMEOUT_S,
) -> EmuOutcome:
    """Execute Tier 3 verification on `emulator-5554` under `EMU_LOCK`."""
    if not release_pkg:
        return EmuOutcome("infra_failed", "", None, f"{repo}: no package configured in registry")

    serial = emulator.EMU_SERIAL
    debug_pkg = registry.debug_package(release_pkg)
    if client is None:
        return EmuOutcome("infra_failed", "", None, "OpenCode service unavailable")

    connect_cb = connect_fn or _default_connect
    boot_cb = boot_fn or _default_boot
    prepare_cb = prepare_fn or _default_prepare
    sanity_cb = sanity_fn or emulator.sanity

    try:
        lease_cm = acquire_emulator_lease(
            serial,
            f"emu_gate:{repo}",
            blocking=False,
            wait_for_internal=True,
            wait_timeout_s=INTERNAL_WAIT_TIMEOUT_S,
        )
        lease_cm.__enter__()
    except BlockingIOError as exc:
        return EmuOutcome("infra_failed", "", None, f"emulator busy: {exc}"[:300])

    try:
        try:
            try:
                dev = connect_cb(serial)
            except (Refusal, DeviceError):
                boot_cb(serial)
                prepare_cb(serial)
                dev = connect_cb(serial)

            pre_checks = sanity_cb(dev, smoke=True)
            if not all(ok for _, ok, _ in pre_checks):
                prepare_cb(serial)
                dev = connect_cb(serial)
                pre_checks = sanity_cb(dev, smoke=True)
            if not all(ok for _, ok, _ in pre_checks):
                bad = ", ".join(f"{n} ({d})" for n, ok, d in pre_checks if not ok)
                return EmuOutcome("infra_failed", "", None, f"emulator sanity failed: {bad}"[:300])

            dev.run("logcat", "-c")
            try:
                dev.run("shell", "cmd", "uimode", "night", "no")
            except (DeviceError, OSError):
                pass
        except (Refusal, DeviceError, OSError) as exc:
            return EmuOutcome("infra_failed", "", None, f"emulator setup failed: {exc}"[:300])

        ungranted_first = significance.needs_ungranted_permission_walk(files_changed)
        pf = install_for_walk(
            repo_path, debug_pkg, dev, run, grant_permissions=not ungranted_first
        )
        if not pf.ok:
            if pf.note.startswith("device error:"):
                return EmuOutcome("infra_failed", "", None, pf.note[:300])
            return EmuOutcome("failed", "", None, pf.note[:300])

        base_runs = Path(runs_dir) if runs_dir is not None else appstate.RUNS_DIR
        out_dir = base_runs / f"autoland-{repo}-{_uid()}"
        out_dir.mkdir(parents=True, exist_ok=True)
        brief = walk_brief(
            repo,
            serial,
            out_dir,
            Path(repo_path),
            debug_pkg,
            pf.build_sha,
            commits,
            task_summaries,
            files_changed,
            ungranted_first=ungranted_first,
        )

        import session_runner

        def _record(sid: str, outcome: str) -> None:
            usage.record_from_client(
                client, sid, role="emu_walk", repo=repo,
                extra={"outcome": "infra_failed" if outcome == "parked" else outcome,
                       "tasks": list(task_summaries)[:5]},
            )

        res = session_runner.run_blocking_session(
            client,
            directory=appstate.FOREMAN_ROOT,
            title=f"foreman: autoland-walk {repo}",
            brief=brief,
            permissions=appstate.probe_permissions(
                Path(repo_path),
                out_dir,
                adb_bin=appstate.ADB_DEFAULT,
                serial=serial,
                debug_pkg=debug_pkg,
                allow_grant=ungranted_first,
            ),
            model=model,
            parse_fn=None,
            timeout_s=timeout_s,
            poll_interval_s=poll_interval_s,
            max_attempts=1,
            on_session_finished=_record,
        )
        if not res.ok:
            return EmuOutcome("infra_failed", out_dir.name, None, res.error_note[:300])

        try:
            post_checks = sanity_cb(dev, smoke=False)
        except (Refusal, DeviceError, OSError) as exc:
            return EmuOutcome("infra_failed", out_dir.name, None, f"post-walk sanity error: {exc}"[:300])

        report = checker.check_bundle(
            out_dir,
            debug_pkg,
            release_pkg,
            post_checks,
            allow_permission_dialog_first=ungranted_first,
        )
        if not report.passed:
            summary = "; ".join(f"{f.rule_id}@{f.shot}: {f.measured}" for f in report.findings[:4])
            has_emu_sanity = any(f.rule_id == "post-emu-sanity" for f in report.findings)
            harness_only = bool(report.findings) and all(
                f.rule_id == "bundle-valid"
                or (f.rule_id == "xml-app-present" and f.measured == "missing or unparseable XML")
                for f in report.findings
            )
            status = "infra_failed" if (has_emu_sanity or harness_only) else "failed"
            return EmuOutcome(status, out_dir.name, report, f"contract check failed: {summary}"[:300])
        return EmuOutcome(
            "passed",
            out_dir.name,
            report,
            f"{report.screens_checked} screen(s) verified on {serial}",
        )
    finally:
        lease_cm.__exit__(None, None, None)
