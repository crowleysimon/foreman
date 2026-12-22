#!/usr/bin/env python3
"""foreman CLI. Exposes `review`, `bundle`, `assemble`, `serve`, `benchmark`,
`roam`, `emu-prepare` (agent-ready TT9 emulator) and `emu-sanity` (prove it)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import appstate  # noqa: E402
from bundle import read_bundle  # noqa: E402
from explore import MAX_S, MAX_STEPS  # noqa: E402

# The emulator rig's one shared identity: same serial and same vendored APK
# whichever command touches it, so "prepare" and "sanity" can never point at
# two different rooms. Values live in emulator.py; here only as references to
# avoid importing the module on every CLI invocation for tab-completion speed.
EMULATOR_SERIAL = "emulator-5554"


def emulator_vendor_apk() -> str:
    from emulator import VENDOR_APK
    return str(VENDOR_APK)


def cmd_review(args: argparse.Namespace) -> int:
    """Print a text triage view. The browser UI is Task 7."""
    b = read_bundle(Path(args.run))
    print(f"{b.meta.app}  {b.meta.source}  {b.meta.build_sha}  {len(b.shots)} shots")
    for s in b.shots:
        print(f"  [{s.index:04d}] {s.route:<20} {s.name}")
    return 0


def cmd_bundle(args: argparse.Namespace) -> int:
    """Validate an already-assembled bundle directory."""
    b = read_bundle(Path(args.run))
    print(json.dumps({
        "app": b.meta.app, "source": b.meta.source, "shots": len(b.shots),
        "keys": len(b.keys), "routes": list(b.routes),
    }, indent=2))
    return 0


def cmd_brief(args: argparse.Namespace) -> int:
    """Print the brief for one queued task, ready to paste into opencode.

    Shares brief_for with the dispatcher, so the unattended and hand-driven
    paths cannot drift apart.
    """
    from dispatch import brief_for
    from registry import load as load_registry
    from sweepbridge import load_queue

    task = next((t for t in load_queue(args.repo) if t.id == args.task), None)
    if task is None:
        print(f"{args.repo}: no queued task {args.task!r}", file=sys.stderr)
        return 1
    try:
        root = load_registry().path(args.repo)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(brief_for(task, root))
    return 0


def cmd_prove(args: argparse.Namespace) -> int:
    """Prove the change already in the working tree, then gate it.

    Shares prove_and_record with the UI's Prove button, so the two cannot
    disagree about what a proof is.
    """
    from dispatch import prove_and_record

    b = prove_and_record(args.repo, args.task, Path(args.app_root),
                         test_name=args.test_name)
    e = b.entries[0]
    print(f"batch {b.id}: {e.task_id}")
    print(f"  prove: {e.status}" + (f" - {e.note}" if e.note else ""))
    if b.gate:
        print(f"  gate:  {'passed' if b.gate['passed'] else 'FAILED'} - {b.gate['reason']}")
    return 0 if e.status == "done" and (b.gate or {}).get("passed") else 1


def cmd_serve(args: argparse.Namespace) -> int:
    import server

    server.serve(host=args.host, port=args.port,
                 probe_serial=args.probe_serial)
    return 0


def cmd_app(args: argparse.Namespace) -> int:
    import desktop

    return desktop.run_app(host=args.host, port=args.port)


def cmd_install_desktop(_args: argparse.Namespace) -> int:
    import desktop

    entry, icon = desktop.install_desktop_entry()
    print(f"installed {entry}")
    print(f"installed {icon}")
    return 0


def cmd_assemble(args: argparse.Namespace) -> int:
    """Assemble raw recorded artifacts into a validated run bundle."""
    from capture import Recorder, load_keymap

    src = Path(args.source)
    out = Path(args.out)

    rec = Recorder(
        app=args.app,
        device=args.device,
        source="human",
        out=out,
    )

    # Screenshots
    shots_dir = src / "shots"
    if not shots_dir.is_dir():
        print(f"error: {shots_dir} not found", file=sys.stderr)
        return 1
    for p in sorted(shots_dir.iterdir()):
        if p.suffix.lower() != ".png":
            continue
        label = p.stem  # e.g. "0001-home"
        rec.add_shot_file(label, p, args.route)

    # Key events
    keys_raw = src / "keys.raw"
    if keys_raw.is_file():
        km = load_keymap(Path(args.keymap))
        lines = keys_raw.read_text(encoding="utf-8").splitlines()
        n = rec.add_getevent(lines, km)
        print(f"  {n} key events from {keys_raw}")

    # Logcat
    logcat_path = src / "logcat.txt"
    if logcat_path.is_file():
        rec.add_logcat(logcat_path.read_text(encoding="utf-8"))

    path = rec.finish(
        build_sha=args.build_sha,
        started=args.started,
        duration_s=float(args.duration),
    )
    print(f"bundle written to {path}")
    return 0


def cmd_roam(args: argparse.Namespace) -> int:
    """Drive one app and report what the walk measured -- and did not."""
    from device import DeviceError, Refusal
    from roam import report, roam

    try:
        out, gap = roam(
            app=args.app, app_root=Path(args.app_root), pkg=args.pkg,
            activity=args.activity, out=Path(args.out), adb=Path(args.adb),
            serial=args.serial,
            keymap_path=Path(args.keymap) if args.keymap else None,
            max_steps=args.max_steps, max_s=args.max_s,
        )
    except Refusal as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    except DeviceError as exc:
        # adb died before a partial walk could exist (the first capture, a
        # precondition probe): named, never a raw traceback out of an
        # instrument that could not see the app.
        print(f"device error: {exc}", file=sys.stderr)
        return 1
    print(f"bundle: {out}")
    print(report(gap))
    return 0


def cmd_emu_prepare(args: argparse.Namespace) -> int:
    """Make the F25 AVD agent-ready: boot if absent, geometry, vendored TT9,
    IME selection, device-parity prefs (see emulator.py's module docstring
    for the why of each). Idempotent; run after every fresh boot."""
    from pathlib import Path as _P
    from device import DeviceError, Refusal, connect
    import emulator
    try:
        connect(_P(args.adb), args.serial)
    except (Refusal, DeviceError) as exc:
        if args.no_boot:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        print(f"booting AVD {emulator.EMU_AVD} ...", file=sys.stderr)
        try:
            emulator.boot_emulator(
                emu_bin=_P(args.emulator_bin or emulator.EMU_BIN),
                adb_path=args.adb, serial=args.serial)
        except (Refusal, DeviceError) as exc2:
            print(f"refused: {exc2}", file=sys.stderr)
            return 1
    try:
        emulator.prepare(adb_path=args.adb, apk=_P(args.apk), serial=args.serial)
    except (Refusal, DeviceError) as exc:
        print(f"{type(exc).__name__.lower()}: {exc}", file=sys.stderr)
        return 1
    print(f"emu ready: {args.serial} -- TT9 selected with device parity")
    return 0


def cmd_emu_sanity(args: argparse.Namespace) -> int:
    """Prove the rig still is agent-ready, as named checks; exit 1 on any
    failed check so scripts and agents gate on it."""
    from emulator import sanity
    from device import connect, DeviceError, Refusal
    try:
        dev = connect(Path(args.adb), args.serial)
        results = sanity(dev, smoke=args.smoke)
    except (Refusal, DeviceError) as exc:
        print(f"{type(exc).__name__.lower()}: {exc}", file=sys.stderr)
        return 1
    failed = 0
    for name, ok, detail in results:
        print(f"{'ok  ' if ok else 'FAIL'}  {name:<22} {detail}")
        failed += 0 if ok else 1
    if failed:
        print(f"\n{failed} check(s) failed -- the rig is not agent-ready;"
              " run foreman.py emu-prepare", file=sys.stderr)
        return 1
    return 0


def cmd_usage(args: argparse.Namespace) -> int:
    """Print recorded token and cost usage, grouped for optimization work."""
    import usage as usage_mod
    print(usage_mod.format_report(usage_mod.report(args.days), args.by))
    return 0


def cmd_metrics(args: argparse.Namespace) -> int:
    """Print factory trust metrics (landings, auto-land share, revert rate, slop catches)."""
    import metrics as metrics_mod
    print(metrics_mod.format_report(metrics_mod.compute(days=args.days)))
    return 0


def cmd_fuzz(args: argparse.Namespace) -> int:
    """Run a seeded property-based keypad UI fuzz walk against one app."""
    import fuzz as fuzz_mod
    import registry
    from device import connect, DeviceError, Refusal

    reg = registry.load()
    entry = reg.apps.get(args.app)
    pkg = args.pkg or (registry.debug_package(entry.package) if entry and entry.package else "")
    if not pkg:
        print(f"error: unknown app {args.app!r} and no --pkg supplied", file=sys.stderr)
        return 1
    activity = args.activity or (entry.activity if entry else "")
    try:
        dev = connect(Path(args.adb), args.serial)
        rep = fuzz_mod.run_fuzz(
            dev, pkg, activity=activity,
            steps=args.steps, seed=args.seed, check_every=args.check_every,
        )
    except (Refusal, DeviceError, ValueError) as exc:
        print(f"{type(exc).__name__.lower()}: {exc}", file=sys.stderr)
        return 1
    print(rep.summary)
    return 0 if rep.passed else 1


def cmd_adaptive_probe(args: argparse.Namespace) -> int:
    """Run live-UI-driven route-complete keypad probe(s) via walkctl."""
    import adaptive_probe
    argv = ["--serial", args.serial, "--adb", args.adb,
            "--max-states", str(args.max_states),
            "--max-depth", str(args.max_depth),
            "--max-seconds", str(args.max_seconds)]
    if args.no_dark:
        argv.append("--no-dark")
    if args.all:
        argv.append("--all")
    elif args.app:
        argv.extend(["--app", args.app])
    else:
        print("error: specify --app <name> or --all", file=sys.stderr)
        return 1
    return adaptive_probe.main(argv)


def _split_csv(values: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in values or []:
        for part in str(raw).split(","):
            value = part.strip()
            if value:
                out.append(value)
    return out


def cmd_benchmark(args: argparse.Namespace) -> int:
    """Compare models on the same real queue tasks in isolated worktrees."""
    import benchmark

    models = _split_csv(args.models)
    tasks = _split_csv(args.tasks)
    try:
        weights = (benchmark.parse_weights(args.weights)
                   if getattr(args, "weights", "") else None)
        report = benchmark.run_benchmark(
            repo=args.repo,
            suite=args.suite or None,
            model_values=models,
            task_ids=tasks,
            source=args.source,
            limit=args.limit,
            trials=args.trials,
            base_ref=args.base,
            keep_worktrees=args.keep_worktrees,
            out_path=Path(args.out) if args.out else None,
            weights=weights,
            rank_by=getattr(args, "rank_by", "overall"),
            max_attempts=args.max_attempts,
            max_cost_usd=args.max_cost,
            on_progress=lambda line: print(line, file=sys.stderr, flush=True),
            poll_interval_s=args.poll_interval,
            turn_timeout_s=args.turn_timeout,
        )
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(benchmark.format_report(report))
    print(f"\nresult: {report.get('out_path', '')}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="foreman")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("review", help="text triage view of one run")
    r.add_argument("run", help="path to a run-bundle directory")
    r.set_defaults(fn=cmd_review)

    b = sub.add_parser("bundle", help="validate a run bundle")
    b.add_argument("run", help="path to a run-bundle directory")
    b.set_defaults(fn=cmd_bundle)

    a = sub.add_parser("assemble", help="assemble raw artifacts into a run bundle")
    a.add_argument("source", help="directory with raw artifacts (shots/, keys.raw, logcat.txt)")
    a.add_argument("out", help="output run-bundle directory")
    a.add_argument("--app", required=True, help="app name")
    a.add_argument("--build-sha", required=True, help="build SHA")
    a.add_argument("--device", required=True, help="device identifier")
    a.add_argument("--started", required=True, help="ISO 8601 start time")
    a.add_argument("--duration", required=True, help="duration in seconds")
    a.add_argument("--keymap", default="keymap.json", help="path to keymap.json")
    a.add_argument("--route", default="Home", help="route label for screenshots (default: Home)")
    a.set_defaults(fn=cmd_assemble)

    s = sub.add_parser("serve", help="run the review UI")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8766)
    s.add_argument("--probe-serial", default="",
                   help="send every probe to this device (e.g. emulator-5554) "
                        "instead of the registry's handset")
    s.set_defaults(fn=cmd_serve)

    ap = sub.add_parser("app", help="run Foreman in a desktop window")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8766)
    ap.set_defaults(fn=cmd_app)

    inst = sub.add_parser("install-desktop",
                          help="install the Foreman desktop entry and icon")
    inst.set_defaults(fn=cmd_install_desktop)

    br = sub.add_parser("brief", help="print a task's brief, ready to paste")
    br.add_argument("--repo", required=True)
    br.add_argument("--task", required=True)
    br.set_defaults(fn=cmd_brief)

    pv = sub.add_parser("prove", help="prove the change in the tree, then gate")
    pv.add_argument("--repo", required=True)
    pv.add_argument("--app-root", required=True)
    pv.add_argument("--task", required=True)
    pv.add_argument("--test-name", default="")
    pv.add_argument("--quiet", action="store_true")
    pv.set_defaults(fn=cmd_prove)

    bm = sub.add_parser(
        "benchmark",
        help="compare models on the same real queue tasks in isolated worktrees")
    bm.add_argument("--suite", default="",
                    help="reproducible suite name (under config/benchmark_suites/) or JSON path")
    bm.add_argument("--repo", default="",
                    help="registered app name (required without --suite; filters when with --suite)")
    bm.add_argument("--models", action="append", required=True,
                    help="model ref(s), comma-separated or repeated")
    bm.add_argument("--tasks", action="append", default=[],
                    help="task/case id(s), comma-separated; default all matching")
    bm.add_argument("--source", default="",
                    help="limit tasks by source: review|proposal|plan|sweep")
    bm.add_argument("--limit", type=int, default=0,
                    help="max tasks/cases to benchmark (0 = all matching)")
    bm.add_argument("--trials", type=int, default=1,
                    help="trials per task/model (default 1)")
    bm.add_argument("--max-attempts", type=int, default=1,
                    help="max agent attempts per trial (default 1)")
    bm.add_argument("--max-cost", type=float, default=4.0,
                    help="stop before the next trial once spend hits this USD cap (default 4.0; 0 disables)")
    bm.add_argument("--base", default="",
                    help="git ref to check out for ad-hoc --repo runs (default HEAD)")
    bm.add_argument("--out", default="",
                    help="JSON report path (default benchmarks/<id>/result.json)")
    bm.add_argument("--weights", default="",
                    help="score weights, e.g. cost=0.35,correctness=0.50,speed=0.15")
    bm.add_argument("--rank-by", default="overall",
                    choices=("overall", "cost", "correctness", "speed"),
                    help="rank summary by this score (default overall)")
    bm.add_argument("--keep-worktrees", action="store_true",
                    help="keep trial worktrees for inspection")
    bm.add_argument("--poll-interval", type=float, default=1.0,
                    help="session poll interval in seconds (default 1.0)")
    bm.add_argument("--turn-timeout", type=float, default=900.0,
                    help="seconds allowed per agent turn (default 900)")
    bm.set_defaults(fn=cmd_benchmark)

    r = sub.add_parser("roam", help="drive one app and report what the walk measured")
    r.add_argument("--app", required=True)
    r.add_argument("--app-root", required=True)
    r.add_argument("--pkg", required=True)
    r.add_argument("--activity", required=True)
    r.add_argument("--out", required=True)
    r.add_argument("--adb", default=appstate.ADB_DEFAULT)
    r.add_argument("--serial", default=None)
    r.add_argument("--keymap", default=None)
    r.add_argument("--max-s", type=float, default=MAX_S,
                   help="walk time bound in seconds (default: %(default)s)")
    r.add_argument("--max-steps", type=int, default=MAX_STEPS,
                   help="walk key-event bound, replays included "
                        "(default: %(default)s)")
    r.set_defaults(fn=cmd_roam)

    ep = sub.add_parser("emu-prepare",
                        help="make the F25 AVD agent-ready (TT9 + parity)")
    ep.add_argument("--adb", default=appstate.ADB_DEFAULT)
    ep.add_argument("--emulator", dest="emulator_bin",
                    default=None, help="path to the emulator binary")
    ep.add_argument("--apk", default=str(emulator_vendor_apk()),
                    help="TT9 apk to install (default: vendored, pinned)")
    ep.add_argument("--serial", default=EMULATOR_SERIAL,
                    help="emulator serial (default: %(default)s)")
    ep.add_argument("--no-boot", action="store_true",
                    help="refuse instead of booting when detached")
    ep.set_defaults(fn=cmd_emu_prepare)

    es = sub.add_parser("emu-sanity",
                        help="prove the emulator rig is still agent-ready")
    es.add_argument("--adb", default=appstate.ADB_DEFAULT)
    es.add_argument("--serial", default=EMULATOR_SERIAL)
    es.add_argument("--smoke", action="store_true",
                    help="drive one keystroke inside TT9 TestInput")
    es.set_defaults(fn=cmd_emu_sanity)

    u = sub.add_parser("usage", help="print token and cost usage by stage")
    u.add_argument("--days", type=int, default=30,
                   help="window in days, 0 for all time (default: %(default)s)")
    u.add_argument("--by", default="role",
                   choices=("role", "model", "repo", "tier", "source"),
                   help="breakdown to show (default: %(default)s)")
    u.set_defaults(fn=cmd_usage)

    m = sub.add_parser("metrics", help="print factory trust and revert-rate metrics")
    m.add_argument("--days", type=int, default=30,
                   help="window in days, 0 for all time (default: %(default)s)")
    m.set_defaults(fn=cmd_metrics)

    fz = sub.add_parser("fuzz", help="run seeded property-based keypad UI fuzzing")
    fz.add_argument("--app", required=True, help="registered app name")
    fz.add_argument("--pkg", default="", help="override package name (defaults to <pkg>.debug)")
    fz.add_argument("--activity", default="", help="optional activity name")
    fz.add_argument("--steps", type=int, default=40, help="keypad events to send (default: 40)")
    fz.add_argument("--seed", type=int, default=1, help="RNG seed for replay (default: 1)")
    fz.add_argument("--check-every", type=int, default=5, help="invariant check cadence (default: 5)")
    fz.add_argument("--adb", default=appstate.ADB_DEFAULT)
    fz.add_argument("--serial", default=EMULATOR_SERIAL)
    fz.set_defaults(fn=cmd_fuzz)

    ap = sub.add_parser("adaptive-probe",
                        help="run live-UI-driven route-complete keypad probe(s)")
    ap.add_argument("--app", default="", help="registered app name")
    ap.add_argument("--all", action="store_true", help="probe all registered apps")
    ap.add_argument("--serial", default=EMULATOR_SERIAL)
    ap.add_argument("--adb", default=appstate.ADB_DEFAULT)
    ap.add_argument("--max-states", type=int, default=60)
    ap.add_argument("--max-depth", type=int, default=5)
    ap.add_argument("--max-seconds", type=float, default=300.0)
    ap.add_argument("--no-dark", action="store_true")
    ap.set_defaults(fn=cmd_adaptive_probe)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
