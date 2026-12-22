"""Probe sessions: the device explorer.

One-shot OpenCode sessions that drive an installed app on the family's real
handset with read-only adb actions and record what they see as a run bundle
with per-shot observations. The output is evidence, not a verdict: it lands
in Review and a human judges it.

The walk is targeted, never a sample: the app's own device checklist -- its
unticked items, in order -- or, when no item is unticked, the app's declared
nav routes. There is no fixed shot count; the targets bound the walk.

Constraint 7: a probe never writes to an app. It is a sensor with a notepad.
A probe that asks a question parks like anything else and is never answered
automatically.
"""
from __future__ import annotations

import dataclasses
import json
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

import appstate
import plans
from bundle import read_bundle
from opencode_client import ServiceError, ServiceUnavailable, idle_state
from sweepbridge import route_to_composable
import usage

PROBES_DIR: Path = appstate.data_path("probes")
STATUSES = ("running", "parked", "done", "failed")

# The registry names the reference handset per app; an app with no serial gets
# the emulator. Two apps that both resolve to this serial are probing one
# device and must not run at once.
DEFAULT_SERIAL = "emulator-5554"


def serial_for(app: str, registry, override: str = "") -> str:
    """The serial a probe of `app` would drive.

    `override` wins outright, and exists for one reason: the registry pins
    each app to the reference handset, but an emulator walk is the cheaper
    first gate (now that the TT9 rig gives the emulator device parity). The
    registry value is next; an app absent from the registry has no serial,
    so it falls back like an unset one.
    """
    if override:
        return override
    entry = registry.apps.get(app)
    return ((entry.serial if entry is not None else "") or DEFAULT_SERIAL)


def PROBE_PERMISSIONS(app_path: Path) -> list[dict]:
    """Shell, plus external_directory access to the Development tree and the
    app tree: reads and writes.

    The permission cannot express read-only, and these rules do not: measured
    2026-10-05, the `write` tool succeeds under them with no park
    (OPENCODE-SERVICE.md, "Probe permissions (measured)"). The session
    is rooted in foreman, so the app source is external; a probe that wants
    the key map parks without the rule. The brief's forbidden list is the
    guard, exactly as it is for shell: the ruleset is the small surface, the
    brief carries the discipline.
    """
    return [appstate.development_permission(),
            {"action": "external_directory",
             "resource": str(Path(app_path) / "*"), "effect": "allow"},
            {"action": "shell", "resource": "*", "effect": "allow"}]


@dataclass(frozen=True)
class Probe:
    id: str
    app: str
    session_id: str
    status: str
    note: str
    question: dict | None
    started: str
    bundle: str        # the run directory's name under appstate.RUNS_DIR
    error_kind: str = ""
    finished: str = ""
    build_sha: str = ""
    serial: str = ""


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _uid() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def new_id(app: str) -> str:
    return f"{app}-{_uid()}"


def new_run_dir(app: str) -> Path:
    """Where a new probe's bundle goes. The agent creates the directory."""
    return appstate.RUNS_DIR / f"probe-{app}-{_uid()}"


def _path(pid: str) -> Path:
    return PROBES_DIR / f"{pid}.json"


def save(p: Probe) -> None:
    appstate.write_json(_path(p.id), dataclasses.asdict(p))


def load(pid: str) -> Probe:
    raw = appstate.read_json(_path(pid), None, want=dict)
    if raw is None:
        raise ValueError(f"{_path(pid)}: no such probe")
    allowed = {f.name for f in dataclasses.fields(Probe)}
    clean = {k: v for k, v in raw.items() if k in allowed}
    try:
        return Probe(**clean)
    except TypeError as exc:
        raise ValueError(f"{_path(pid)}: malformed probe ({exc})") from exc


def list_probes() -> list[str]:
    if not PROBES_DIR.is_dir():
        return []
    return sorted(p.stem for p in PROBES_DIR.glob("[!.]*.json"))


def load_all() -> tuple[list[Probe], list[str]]:
    """Every readable probe plus the ids of unreadable records.

    Periodic server loops use this so one corrupt file cannot stall polling;
    `load` keeps the strict-read contract for any caller that asked for a
    specific record.
    """
    good: list[Probe] = []
    bad: list[str] = []
    for pid in list_probes():
        try:
            good.append(load(pid))
        except (ValueError, OSError):
            bad.append(pid)
    return good, bad


def active_for(app: str) -> Probe | None:
    for p in load_all()[0]:
        if p.app == app and p.status in ("running", "parked"):
            return p
    return None


# The app's own device checklist, wherever the family keeps it: the
# guidelines' name first, then the older name four apps still use. The
# first file with unticked items wins; a fully-ticked one falls through to
# the next, so an app mid-rename is not shadowed by the wrong file.
CHECKLIST_PATHS: tuple[str, ...] = (
    "docs/testing/manual-device-checklist.md",
    "docs/device-checklist.md",
)

# The probe's own stop, in minutes. There is no shot cap any more -- the
# targets bound the walk -- so this wall clock is the only limit, and it is
# what keeps a wedged or over-ambitious session from running all night.
PROBE_BUDGET_MIN = 30

# One unticked checklist line. `- [x]`/`- [X]` lines are verified and never
# match; a nested checkbox is its own item (see unchecked_items).
_CHECKBOX_UNTICKED = re.compile(r"^\s*-\s*\[ \]\s+(.+?)\s*$")
# A nested bullet under an item: a sub-note (`- **PARTIAL**: ...`), a nested
# checkbox that became its own item, or a ticked one that never did. None of
# them is the item's text.
_NESTED_BULLET = re.compile(r"^\s*[-*]\s")


def _unchecked_items_with_lines(markdown: str) -> list[tuple[int, str]]:
    """The unticked `- [ ]` items of a device checklist with 1-based line numbers."""
    items: list[tuple[int, str]] = []
    current: list[str] | None = None
    current_line = 0

    def close() -> None:
        nonlocal current
        if current is not None:
            items.append((current_line, " ".join(current)))
            current = None

    for line_no, line in enumerate(markdown.splitlines(), 1):
        m = _CHECKBOX_UNTICKED.match(line)
        if m:
            close()
            current_line = line_no
            current = [m.group(1)]
        elif current is None:
            continue
        elif _NESTED_BULLET.match(line) or not line.strip():
            close()
        else:
            current.append(line.strip())
    close()
    return items


def unchecked_items(markdown: str) -> tuple[str, ...]:
    """The unticked `- [ ]` items of a device checklist, in file order.

    An item is its own line plus any plain wrapped continuation, joined with
    spaces -- the family's items wrap mid-sentence, and a target cut at the
    line break names half a flow. A nested bullet (`- **PARTIAL**: ...`), a
    nested checkbox (which is its own item) or a blank line ends the item;
    status annotation is not part of the target.
    """
    return tuple(text for _, text in _unchecked_items_with_lines(markdown))


@dataclass(frozen=True)
class Targets:
    """What a probe drives, and where the list came from.

    `kind` is one of three, each with its own brief voice:
      "checklist" -- the app's own unticked device-checklist items, the
                     primary target source; `source` is the file read;
      "routes"    -- the app's declared nav route names, resolved and
                     conditional branches alike (sweep's nav reader), the
                     fallback when no checklist item is unticked;
      "none"      -- no unticked item and no declared route to work from;
                     the brief falls back to walking the app's screens.
    `items` are plain strings as the source wrote them -- raw checklist
    text or route names -- in the source's own order. Nothing here is a
    measurement: "routes" are what the app declares, never routes measured
    as unprobed.
    `item_ids` carries the corresponding `plans.PlanItem.id` (`plan:...`)
    for each checklist item when `repo` was provided, or `""` otherwise.
    """
    kind: str
    items: tuple[str, ...]
    source: str
    item_ids: tuple[str, ...] = ()


def probe_targets(app_path: Path | str, repo: str = "") -> Targets:
    """The probe's target list: the first checklist's unticked (and not yet
    marked done in Foreman's plans_state) items, or the app's declared nav
    routes when no item is unticked, or nothing to name."""
    app = Path(app_path)
    by_rel_line: dict[tuple[str, int], plans.PlanItem] = {}
    if repo and app.is_dir():
        for it in plans.scan_checklists(app, repo):
            by_rel_line[(it.source_path, it.line_no)] = it
    for rel in CHECKLIST_PATHS:
        path = app / rel
        if not path.is_file():
            continue
        raw_items = _unchecked_items_with_lines(path.read_text(encoding="utf-8"))
        filtered_text: list[str] = []
        filtered_ids: list[str] = []
        for line_no, text in raw_items:
            plan_item = by_rel_line.get((rel, line_no))
            if plan_item is not None and plan_item.done:
                continue
            filtered_text.append(text)
            filtered_ids.append(plan_item.id if plan_item is not None else "")
        if filtered_text:
            return Targets(
                kind="checklist",
                items=tuple(filtered_text),
                source=str(path),
                item_ids=tuple(filtered_ids),
            )
    resolved, unresolved = route_to_composable(app)
    names = tuple(resolved) + tuple(unresolved)
    if names:
        return Targets(kind="routes", items=names, source="")
    return Targets(kind="none", items=(), source="")


def probe_brief(app: str, serial: str, out_dir: Path, app_path: Path,
                pkg: str, build_sha: str) -> str:
    out = str(out_dir)
    app_src = str(app_path)
    adb = appstate.ADB_DEFAULT
    targets = probe_targets(app_path, repo=app)
    checklist_results_line = ""
    if targets.kind == "checklist":
        target_lines = []
        for n, item in enumerate(targets.items, 1):
            iid = targets.item_ids[n - 1] if n - 1 < len(targets.item_ids) else ""
            prefix = f"[{iid}] " if iid else ""
            target_lines.append(f"{n}. {prefix}{item}")
        target_block = (
            f"Your targets are the unticked items of the app's own device\n"
            f"checklist at {targets.source} -- drive them in order, not a\n"
            "sample:\n"
            + "\n".join(target_lines)
            + "\n\nAn item that needs a human or the real hardware -- a\n"
            "reboot, speaking into the microphone, a key press the checklist\n"
            "itself says needs a getevent session -- is skipped and left to\n"
            "the checklist.\n")
        checklist_results_line = (
            f"* {out}/checklist-results.json: a JSON object mapping each checklist target ID\n"
            "  (the `plan:...` tag shown in brackets above) to\n"
            '  {"status": "pass" | "fail" | "skip", "note": "<one sentence>"};\n'
            '  mark "pass" ONLY if you actually drove and verified it on the device,\n'
            '  "fail" if you observed a defect, and "skip" if it needs a human or\n'
            "  real hardware (reboot, microphone, getevent). Passing items are\n"
            "  automatically marked done in Foreman's checklist state.\n"
        )
    elif targets.kind == "routes":
        target_block = (
            "Your targets are the app's declared nav routes -- it has no\n"
            "unticked device-checklist item to work from, so these flows are\n"
            "what to drive:\n"
            + "\n".join(f"{n}. {item}"
                        for n, item in enumerate(targets.items, 1))
            + "\n\nDrive each flow past its entry state: the behaviour while\n"
            "driven is the evidence, not a screenshot of where it starts.\n")
    else:
        target_block = (
            "Your targets: no unticked device-checklist item and no declared\n"
            "nav route to work from, so walk it from its first screen and\n"
            "capture every distinct state the keypad reaches.\n")
    walkctl = Path(__file__).resolve().parent / "walkctl.py"
    return f"""You are probing the {app} Android app (the debug copy, package
`{pkg}`) on the device `{serial}` (build `{build_sha}`). Foreman built and
installed this copy moments ago. Find defects a screenshot walk cannot: keypad
flows, text-entry behaviour, live content, and geometry at 200dp. A screenshot
shows a screen; you must show what the screen does when it is driven.

Use Foreman's keypad-only walk driver (`python3 {walkctl}`) — it drives
`{serial}` via `{adb}`, prints a compact screen summary, and writes
`{out}/shots/`, `{out}/xml/`, monotonic `keys.ndjson`, `notes.json`,
`shots/routes.json`, `route-map.json`, `meta.json` (`source: "probe"`), and
`logcat.txt` deterministically:

1. Start and launch the app:
   `python3 {walkctl} init --out {out} --app {app} --pkg {pkg} --sha {build_sha} --serial {serial} --adb {adb}`
2. Drive the app with hardware keys (`up`, `down`, `left`, `right`, `ok`, `back`, `call`, `star`, `hash`, `0`..`9`, `space`, `del`) or text entry:
   `python3 {walkctl} press --out {out} down ok`
   `python3 {walkctl} type --out {out} "sample text"`
   (Or inspect without pressing: `python3 {walkctl} read --out {out}`)
3. Capture each state in BOTH light and dark modes with a concise defect/target note:
   `python3 {walkctl} capture --out {out} <short-label> --dark --note "<one sentence>"`
4. Finalise the bundle and stop (after targets are done, or about {PROBE_BUDGET_MIN} minutes):
   `python3 {walkctl} finish --out {out}`

Read-only diagnostics (`{adb} -s {serial} shell logcat -d` and `dumpsys`) are
also allowed if you need to inspect a crash or state. The app's source is
readable at `{app_src}` if you need the key map or intended behaviour --
read-only, under the same forbidden rule below.

Forbidden: install or uninstall anything, change any setting, clear app data,
use touch/tap/swipe, manually edit `keys.ndjson`/`routes.json`/`route-map.json`/`meta.json`,
or edit any repository -- not the app's, not foreman's. You are a sensor with
a notepad, never a fixer.

{target_block}
Capture the states the targets produce -- at least one, and as many as they
need; there is no small shot count to stay under. Stop when the targets are
done, or after about {PROBE_BUDGET_MIN} minutes have passed.
{checklist_results_line}
Nobody can answer questions: do not ask, do not wait. Stop once `walkctl finish`
succeeds.
"""


def _bundle_root(p: Probe) -> Path:
    return appstate.RUNS_DIR / p.bundle


def start(app: str, serial: str, client, model, out_dir: Path,
          app_path: Path, pkg: str, build_sha: str) -> Probe:
    p = Probe(id=new_id(app), app=app, session_id="", status="running",
              note="", question=None, started=_stamp(),
              bundle=Path(out_dir).name, build_sha=str(build_sha or ""),
              serial=str(serial or ""))
    sid = client.create_session(appstate.FOREMAN_ROOT, f"foreman: probe {app}",
                                model=model,
                                permissions=PROBE_PERMISSIONS(app_path))
    p = replace(p, session_id=sid)
    save(p)
    try:
        client.prompt(sid, probe_brief(app, serial, out_dir, app_path, pkg,
                                       build_sha))
    except (ServiceError, ServiceUnavailable, OSError,
            UnicodeDecodeError) as exc:
        # A brief that cannot be built (an unreadable or non-UTF-8
        # checklist) must fail the probe, not escape after the record was
        # saved running -- a wedged 'running' record blocks every later
        # probe of the app.
        return replace_and_save(p, status="failed", error_kind="service_error",
                                finished=_stamp(),
                                note=f"prompt failed: {exc}"[:300])
    return p


def replace_and_save(p: Probe, **fields) -> Probe:
    out = replace(p, **fields)
    save(out)
    return out


def _normalize_checklist_status(raw) -> str:
    if isinstance(raw, dict):
        val = raw.get("status", "")
    elif isinstance(raw, str):
        val = raw
    else:
        val = ""
    s = str(val).strip().lower()
    if s in ("pass", "passed", "ok", "verified"):
        return "pass"
    if s in ("fail", "failed", "defect"):
        return "fail"
    if s in ("skip", "skipped", "hardware", "manual"):
        return "skip"
    return ""


def apply_checklist_results(p: Probe, app_path: Path | str) -> dict[str, int]:
    """Read `<bundle>/checklist-results.json` and mark verified `"pass"` items
    done in Foreman's `plans_state/` (never modifying the app repository).

    Gracefully returns zeros if the file is missing, unreadable, or malformed.
    """
    summary = {"passed": 0, "failed": 0, "skipped": 0, "marked": 0}
    results_path = _bundle_root(p) / "checklist-results.json"
    if not results_path.is_file():
        return summary
    try:
        raw = json.loads(results_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return summary

    entries: list[tuple[str, object]] = []
    if isinstance(raw, dict):
        entries = [(str(k), v) for k, v in raw.items()]
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                key = item.get("id") or item.get("item") or item.get("target")
                if key:
                    entries.append((str(key), item))
    else:
        return summary

    root = Path(app_path)
    plan_items = plans.scan_checklists(root, p.app) if root.is_dir() else []
    by_id = {it.id: it for it in plan_items}
    by_detail = {it.detail.strip().lower(): it for it in plan_items}

    for key, val in entries:
        status = _normalize_checklist_status(val)
        if status == "pass":
            summary["passed"] += 1
            target = by_id.get(key.strip()) or by_detail.get(key.strip().lower())
            if target is not None and not target.done:
                if plans.mark_done(root, target.id, plan_items, True):
                    summary["marked"] += 1
        elif status == "fail":
            summary["failed"] += 1
        elif status == "skip":
            summary["skipped"] += 1
    return summary


def poll(p: Probe, client, app_path: Path | None = None) -> Probe:
    import session_runner
    res = session_runner.poll_session(client, p.session_id)
    if res.state == "paused":
        return p                    # the service is down; the probe is paused
    if res.state == "parked":
        if p.status != "parked" or p.question != res.park_snapshot:
            return replace_and_save(p, status="parked", question=res.park_snapshot)
        return p
    if res.state == "running":
        if p.status != "running":
            return replace_and_save(p, status="running", question=None)
        return p
    if res.state == "failed" and not res.outcome:
        return replace_and_save(p, status="failed", error_kind=res.error_kind,
                                finished=_stamp(), note=res.error_note)
    usage.record_from_client(client, p.session_id, role="probe", repo=p.app,
                             extra={"app": p.app, "outcome": res.outcome})
    if res.state == "failed":
        return replace_and_save(p, status="failed", question=None,
                                error_kind=res.error_kind, finished=_stamp(),
                                note=res.error_note)
    try:
        b = read_bundle(_bundle_root(p))
    except (ValueError, OSError) as exc:
        return replace_and_save(p, status="failed", question=None,
                                error_kind="invalid_bundle", finished=_stamp(),
                                note=f"bundle invalid: {exc}"[:300])
    # Any valid bundle is not enough: it must be this probe's evidence, or a
    # stale or hand-made bundle at the path would pass the gate.
    if b.meta.source != "probe":
        return replace_and_save(
            p, status="failed", question=None,
            error_kind="invalid_bundle", finished=_stamp(),
            note=f"bundle source is {b.meta.source!r}, expected 'probe'")
    if b.meta.app != p.app:
        return replace_and_save(
            p, status="failed", question=None,
            error_kind="invalid_bundle", finished=_stamp(),
            note=f"bundle app is {b.meta.app!r}, expected {p.app!r}")
    note = f"bundle {p.bundle} written"
    if app_path is not None:
        summary = apply_checklist_results(p, app_path)
        if summary["marked"] > 0:
            note += f"; {summary['marked']} checklist item(s) marked done"
    return replace_and_save(p, status="done", question=None, finished=_stamp(), note=note)
