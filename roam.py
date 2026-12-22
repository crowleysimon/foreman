"""Drive one app and report what the walk measured -- and what it did not.

The gap report is the honest headline of this whole component, and honesty
here means the boundary of the measurement is printed with the measurement.
Measured: how many distinct screens the walk reached (by the app's view
hierarchy), how many key pairs it pressed, how many it could not press and
why, and how many routes the app's nav declares. NOT measured: which declared route each screen
corresponds to. `declared` is read from the app's nav `when`; `reached` is
what the walk actually saw -- two name spaces, and subtracting one from the
other measures name coincidence ("Settings" matched "settings"; nothing else
did), not coverage. The real answer needs the in-app capture hook the design
calls for -- Activity.dispatchKeyEvent naming the nav route on top of the
pixels -- deferred to a later build step.
"""
from __future__ import annotations

import contextlib
import json
import subprocess
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

import appstate
import emu_gate
import emulator
from capture import Recorder, load_keymap
from device import DeviceError, Refusal, connect
from explore import MAX_S, MAX_STEPS, Walk, explore, screen_key
from runner import GIT_TIMEOUT_S
from sweepbridge import route_to_composable


def _key_surface(walk: Walk) -> int:
    """The state/key pairs the walk worked over: states x the key set the
    walk iterates (explore.KEYS). The lookup is deferred to call time on
    purpose: the walk's key set is explore's by construction, and a bound
    copy here would drift from whatever the walk actually pressed.
    """
    from explore import KEYS
    return len(walk.states) * len(KEYS)


@dataclass(frozen=True)
class Gap:
    """What the walk measured, and -- in `notes` -- what it did not.

    There is deliberately no per-route verdict here. `declared` and
    `reached` live in two name spaces (nav route names read from the app's
    source; display labels derived from on-screen text) and are never
    subtracted from one another: the difference is name coincidence, not a
    measurement. Attributing a screen to a nav route needs the in-app
    capture hook (Activity.dispatchKeyEvent), a later build step.

    `screens` is the count of distinct screens by the app's view hierarchy
    (explore.screen_key) -- the measurement. `reached` carries their display
    labels, which may collide (identical text, different screens) and are
    names only. A capture with no app nodes is not in either: it is
    unmeasured (explore.Walk.unmeasured) and counted in the notes.

    `declared_measured` says whether the `declared` count is a measurement at
    all: when the nav reader resolved nothing -- no routes AND no unresolved
    branches -- the zero means "nothing was found to measure" (a mistyped
    --app-root, an app with no nav `when` where sweep looks), and reporting
    it as "measured: 0 declared route(s)" would be an absence dressed as a
    claim.
    """
    declared: tuple[str, ...]   # nav route names read from the app's nav `when`
    reached: tuple[str, ...]    # display labels of the screens reached
    screens: int                # distinct screens reached, by app view hierarchy
    pressed: int                # key pairs actually pressed
    unpressed: int              # state/key pairs not pressed; the reasons
                                # are in the notes (an untried pair, or the
                                # bound -- never a route claim)
    notes: tuple[str, ...]
    declared_measured: bool = True


def _routes(app_root: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(declared routes, unresolved branch names), both straight from sweep's
    nav reader. Nothing is resolved here -- see declared_routes.
    """
    resolved, unresolved = route_to_composable(Path(app_root))
    return tuple(sorted(resolved)), tuple(unresolved)


def declared_routes(app_root: Path) -> tuple[str, ...]:
    """Routes the nav `when` resolves to exactly one composable.

    sweep refuses to resolve a conditional branch -- `if (dark) A() else B()` --
    rather than guessing which screen is 'the route's screen'. Those land in
    the unresolved tuple (see unresolved_routes) and are never claimed as
    coverage either way.

    This tuple alone is half the truth: pair it with unresolved_routes so the
    advertised composition reaches everything the nav reader saw --

        coverage_gap(declared_routes(app_root), walk,
                     unresolved=unresolved_routes(app_root))
    """
    return _routes(app_root)[0]


def unresolved_routes(app_root: Path) -> tuple[str, ...]:
    """Branch names sweep's nav reader refused to resolve, one per branch.

    The other half of the advertised composition (see declared_routes).
    Without it a caller composing coverage_gap(declared_routes(app_root),
    walk) always reports "0 nav branch(es) left unresolved" -- honest about
    what it reported, wrong about the app. The truth must be reachable from
    the public API, not only from the private _routes.
    """
    return _routes(app_root)[1]


def coverage_gap(declared: Sequence[str], walk: Walk,
                 unresolved: Sequence[str] = (),
                 app_root: Path | str | None = None) -> Gap:
    """The measurement, with everything not measured said out loud.

    Measured here: how many distinct screens the walk reached (by the app's
    view hierarchy), how many key pairs it pressed, how many it could not
    press and why, and how many routes the app declares. NOT measured: which declared
    route each screen corresponds to -- pixels and on-screen text cannot
    say, so no route is claimed reached or unreached. Naming one either way
    would be an instrument reporting a confident number it did not measure,
    which is the failure this component exists to prevent; the real answer
    needs the in-app capture hook (Activity.dispatchKeyEvent) naming the nav
    route on top, a later build step.

    `unresolved` is what sweep's nav reader refused to resolve -- a branch
    that composes conditionally and so has no single screen to claim. They are
    named and counted in the notes and claimed as neither coverage nor a gap.
    A caller that reports none gets the count of what it reported (zero) --
    never silence about the question. This unit is self-sufficient: the
    unresolved story lives here, not in whoever composes it.

    When `declared` and `unresolved` are both empty the nav reader resolved
    nothing at all, and "declared: 0" is an absence, not a measurement --
    said so in the notes and in the report (see Gap.declared_measured).
    `app_root`, when the caller knows it, is named so a mistyped path can be
    found again.
    """
    notes: list[str] = []
    if not declared and not unresolved:
        notes.append("no nav `when` resolved"
                     + (f" under {app_root}" if app_root is not None else "")
                     + ": declared routes unmeasured")
    notes.append(
        f"{len(unresolved)} nav branch(es) left unresolved"
        + (f" ({', '.join(unresolved)})" if unresolved else "")
        + ": not claimed as coverage or as a gap"
    )
    if walk.unmeasured:
        notes.append(f"{len(walk.unmeasured)} capture(s) showed no app "
                     "nodes: screen identity unmeasured")
    if walk.truncated:
        notes.append(f"walk truncated: {walk.reason}")
    if walk.untried:
        pairs = ", ".join(f"{u.label} {u.key}" for u in walk.untried)
        reasons = "; ".join(dict.fromkeys(u.reason for u in walk.untried))
        notes.append(
            f"not measured ({reasons}): {pairs} -- an untried pair is "
            "neither coverage nor a gap"
        )
    notes.append(
        "key attribution is approximate: each key is attributed to the "
        "screen reached after the press"
    )
    notes.append(
        "route coverage NOT MEASURED: no screen is attributed to a declared "
        "nav route. Which route a screen is cannot be read from pixels or "
        "on-screen text; measuring it needs the in-app capture hook "
        "(Activity.dispatchKeyEvent) naming the nav route on top -- a later "
        "build step. The declared routes are counted, never claimed reached "
        "or unreached."
    )
    return Gap(
        declared=tuple(declared),
        reached=tuple(walk.distinct),
        screens=len(walk.states),
        pressed=len(walk.steps),
        unpressed=_key_surface(walk) - len(walk.steps),
        notes=tuple(notes),
        declared_measured=bool(declared or unresolved),
    )


def report(gap: Gap) -> str:
    """The gap report as a reader sees it: what was measured, then -- in
    words no reader can mistake for a measurement -- what was not.

    There is no UNREACHED line and never can be: the instrument does not
    measure route coverage (see coverage_gap), and a printed verdict here
    would be read as one however it were labelled. Labels are grouped and
    counted as what they are -- display names that may collide -- so the
    screen count is never inflated by one, nor the label count by repeats.
    A zero that was not measured is never printed as one: see
    Gap.declared_measured.
    """
    labels = sorted(set(gap.reached))
    shown = ", ".join(labels) if labels else "(none)"
    return "\n".join([
        f"measured: {gap.screens} distinct screen(s) by app view hierarchy "
        f"({len(labels)} distinct label(s): {shown})",
        f"measured: {gap.pressed} key pair(s) pressed, {gap.unpressed} "
        f"not pressed (why: the notes below)",
        (f"measured: {len(gap.declared)} declared route(s) in the app's nav"
         if gap.declared_measured
         else "declared routes unmeasured: no nav `when` resolved"),
        "NOT MEASURED: which declared route each screen corresponds to -- "
        "no route is claimed reached or unreached",
    ] + [f"note: {n}" for n in gap.notes])


def roam(app: str, app_root: Path, pkg: str, activity: str, out: Path,
         adb: Path, serial: str | None, keymap_path: Path | None,
         max_steps: int = MAX_STEPS, max_s: float = MAX_S) -> tuple[Path, Gap]:
    """Drive one app and write the run bundle plus the gap report.

    The walk's bounds are passed straight through to `explore`, whose
    defaults they are (see MAX_S for what a walk costs per press); the CLI
    exposes them as --max-steps/--max-s so a walk can be lengthened without
    editing code.

    Every precondition is a refusal before anything is written: no app root,
    no device, an app that is not installed, an `out` that is not one
    directory under RUNS_DIR. build_sha is app_root's git HEAD -- what the
    source says, not proof of what the device runs; the notes say so rather
    than implying it was verified.

    The measured keymap is optional for this walk. Constraint 11's "no
    measured keymap -- refusal" guards against guessed scancodes, and this
    walk sends Android keycodes via `input keyevent` and reads no scancodes
    at all: there is nothing for the keymap to constrain. When it is absent
    the gap report says so rather than staying silent. A keymap that is
    supplied but missing or unparseable is still a raise (constraint 7).
    """
    measured: set | None = None
    if keymap_path is not None:
        if not Path(keymap_path).is_file():
            raise Refusal(f"no measured keymap at {keymap_path}: "
                          "run tools/calibrate-keymap.sh first")
        measured = set(load_keymap(keymap_path).values())
    if not Path(app_root).is_dir():
        raise Refusal(f"app root not found: {app_root}")
    out = Path(out)
    if out.resolve().parent != appstate.RUNS_DIR.resolve():
        raise Refusal(f"a run bundle is one directory under {appstate.RUNS_DIR}: {out}")
    with contextlib.ExitStack() as lease_stack:
        if serial == emulator.EMU_SERIAL:
            try:
                lease_stack.enter_context(
                    emu_gate.acquire_emulator_lease(serial, f"roam:{app}", blocking=False)
                )
            except BlockingIOError as exc:
                raise Refusal(str(exc)) from exc
        dev = connect(adb, serial)
        if serial != emulator.EMU_SERIAL and dev.serial == emulator.EMU_SERIAL:
            try:
                lease_stack.enter_context(
                    emu_gate.acquire_emulator_lease(dev.serial, f"roam:{app}", blocking=False)
                )
            except BlockingIOError as exc:
                raise Refusal(str(exc)) from exc
        if not dev.installed(pkg):
            raise Refusal(f"{pkg} is not installed on {dev.serial}")
        started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        t0 = time.monotonic()
        # `time.sleep` is looked up at call time and handed to `explore`, so the
        # run's waiting can stand aside for a test: the tests patch `time.sleep`
        # globally (mock.patch("time.sleep")) and every wait vanishes.
        # explore's own default was bound at def time and would not see that
        # patch. Production behaviour is identical.
        walk = explore(dev, pkg, activity, max_steps=max_steps, max_s=max_s,
                       sleep=time.sleep)
        rec = Recorder(app=app, device=dev.serial, source="roamer", out=out)
        names = {screen_key(s): s.label for s in walk.states}
        for s in walk.states:
            rec.add_shot_bytes(s.label, s.png, names[screen_key(s)])
        for s in walk.unmeasured:
            # A capture with no app nodes is unmeasured evidence, not a state --
            # and its screenshot is exactly what the evidence is (a crash
            # dialog). Kept in the bundle, counted in the report, never among
            # the screens.
            rec.add_shot_bytes(s.label, s.png, s.label)
        rec.add_keys([
            json.dumps({"t": i * 0.25, "keyCode": st.code, "repeatCount": 0,
                        "route": names.get(screen_key(st.screen),
                                           st.screen.label)},
                       sort_keys=True)
            for i, st in enumerate(walk.steps, 1)
        ])
        git = subprocess.run(["git", "-C", str(app_root), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
        build_sha = git.stdout.strip() if git.returncode == 0 else ""
        notes = ["build_sha is app_root's git HEAD; the roamer does not verify it "
                 "matches the installed build" if build_sha
                 else f"build_sha unknown: no git HEAD at {app_root}"]
        try:
            rec.add_logcat(dev.logcat())
        except DeviceError as exc:
            # adb died at the logcat step -- the same class of failure as a crash
            # mid-walk, one call later. The walk is not the casualty: a bundle's
            # logcat may be empty but must exist, and the report says why it is.
            rec.add_logcat("")
            notes.append(f"logcat unavailable: {exc}")
        path = rec.finish(build_sha=build_sha, started=started,
                          duration_s=time.monotonic() - t0)
    declared, unresolved = _routes(app_root)
    gap = coverage_gap(declared, walk, unresolved, app_root=app_root)
    if measured is None:
        notes.append("no keymap measured; this walk sends Android keycodes "
                     "and does not read scancodes")
    else:
        unmapped = sum(1 for st in walk.steps if st.code not in measured)
        if unmapped:
            notes.append(f"{unmapped} press(es) on keys the measured keymap "
                         "does not cover: sent as input keyevent, not a "
                         "measured physical key of this handset")
    return path, replace(gap, notes=gap.notes + tuple(notes))
