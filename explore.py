"""Bounded key-event exploration of an installed app.

This module is capture and reset on one side, and the bounded search on the
other. Nothing here shells out -- it takes a device and decides what to ask
of it, which is what makes it testable without a phone.

A Screen is a snapshot of one visual state: the pixels, whatever
`uiautomator` reports as on-screen text, and its identity key. Two screens
with the same app view hierarchy are the same state however they were
reached -- and however differently they were rendered.
"""
from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass

from device import ANDROID_KEYCODES, KEYCODES, DeviceError, parse_ui_nodes


@dataclass(frozen=True)
class Screen:
    """One visual state: the pixels, the on-screen text, and its identity.

    `label` is a display name for the screen -- best-effort, approximate, and
    allowed to collide between two screens. `key` is identity, computed once
    at capture and read back by `screen_key(s)`: the hash of the app's own
    view hierarchy (see `capture_screen`). Two screens with the same app
    hierarchy are the same state however they were reached -- and two frames
    of one screen, differing only in rendered pixels (render jitter, a focus
    highlight, the nav pill animating), are one state. A `key` of `""` is
    NOT an identity: it marks the capture unmeasured -- the dump showed no
    nodes of `pkg`, so the instrument did not see the app (see `hier_key`).
    """
    label: str
    png: bytes
    text: str
    key: str


_TEXT_ATTR = re.compile(r"(?:content-desc|text)\s*=\s*['\"]([^'\"]*)['\"]")
_WORD = re.compile(r"\w+", re.UNICODE)


def derive_label(text: str, n: int = 0) -> str:
    """A display name for a screen, derived from what is on it.

    A few distinctive tokens of the `uiautomator` text, normalised to a
    slug -- the app's own chrome first (the title bar) and then the body
    tokens that tell one screen from another, up to three tokens:
    `clock-timers-alarms`, `clock-settings`. The first token alone names
    the app, not the screen: "Clock" is the title of every screen of
    Clock's, so three genuinely different screens all became `clock`.
    When the text says nothing useful, `state-{n}` (n is the capture's
    ordinal). A label names the screen, never the journey that reached it
    -- and it is not identity, which is screen_key's job. Two screens may
    still share a label (same text, different pixels, e.g. a ticking
    status bar); nothing is decided on a label.
    """
    tokens: list[str] = []
    nodes = parse_ui_nodes(text)
    if nodes is not None:
        values = [v for node in nodes for v in (node.desc, node.text) if v]
    else:
        values = _TEXT_ATTR.findall(text)
    for value in values:
        for word in _WORD.findall(value):
            if word.lower() not in tokens:
                tokens.append(word.lower())
    return "-".join(tokens[:3]) if tokens else f"state-{n}"


def capture_screen(dev, n: int = 0, pkg: str = "") -> Screen:
    """Snapshot what the device is showing right now.

    The identity key is computed here, once. With `pkg`, it is the SHA-256
    of that package's own `<node>` tags from the `uiautomator` dump -- the
    dump is already fetched for the label, so identity costs nothing extra,
    and unlike the pixels it does not jitter between two frames of one
    screen (measured on Clock: 7 pixel hashes for 5 real screens, exactly
    5 hierarchy hashes). The nodes are hashed as they are -- text and bounds
    included; a stripped version was measured too coarse to tell a focused
    row from an unfocused one and missed a real navigation. Without `pkg`
    there is no way to tell the app's nodes from the system's, so identity
    falls back to the PNG hash. With `pkg` but zero nodes of it, the app is
    not on screen and identity is `""` -- unmeasured (see `hier_key`).
    """
    png = dev.screencap()
    text = dev.uiautomator_text()
    key = hier_key(text, pkg) if pkg else png_key(png)
    return Screen(label=derive_label(text, n), png=png, text=text, key=key)


def screen_key(s: Screen) -> str:
    """The identity of a screen: `s.key`, computed once at capture.

    Used for `seen`, `tried`, `paths` and `_return_to` -- everywhere the
    question "is this the same screen?" is asked. `""` means unmeasured and
    is an answer to no such question: such a capture never enters `seen`.
    """
    return s.key


def png_key(png: bytes) -> str:
    """The fallback identity: the SHA-256 of a capture's pixels.

    Only for a capture with no package to separate the app's nodes from the
    system's -- see `capture_screen`. The pixels are not identity when the
    hierarchy is available: they jitter between frames of one screen.
    """
    return hashlib.sha256(png).hexdigest()


# Node tags, scanned quote-aware: a raw `>` inside a quoted attribute value
# is data, not the end of the tag (Android's dumper escapes `<` and `&` in
# values but not `>`). `[^>]*` truncated `text="a > b"` at the `>` inside
# the value and two genuinely different screens hashed identically.
_NODE_TAG = re.compile(r"""<node\b(?:[^>"']|"[^"]*"|'[^']*')*>""")
_PKG_ATTR = re.compile(r"""package\s*=\s*['"]([^'"]*)['"]""")


def hier_key(text: str, pkg: str) -> str:
    """The identity of a screen: the SHA-256 of the app's own view hierarchy.

    The `<node>` tags whose `package=` is `pkg`, exactly as the dump reports
    them -- text and bounds included (see `capture_screen` for why). Nodes
    of other packages (the status bar, the nav pill) are not the app's state
    and are excluded, so the system clock ticking cannot split one screen
    into two.

    Zero nodes of `pkg` means the instrument did not see the app -- a crash
    dialog, the launcher, a permission prompt, a black frame -- and there is
    no identity to be had. Such a capture is marked unmeasured with `""`:
    NOT the hash of the empty string, which would be one shared constant
    identity over every unseeable screen (they all became one state) and
    would let `_return_to` verify a relaunch showing a *different* unseeable
    screen as reproduced. `""` is kept out of `seen` and counted in the
    report instead.
    """
    nodes = [tag for tag in _NODE_TAG.findall(text)
             if (m := _PKG_ATTR.search(tag)) and m.group(1) == pkg]
    return (hashlib.sha256("".join(nodes).encode("utf-8")).hexdigest()
            if nodes else "")


# Settling, in seconds: the single source of truth. `explore` defaults to it
# and passes it down to `reset`, so the capture that records a screen and the
# relaunch that tries to reproduce it wait the same amount. The value is
# measured, not guessed -- see `explore`'s docstring for the numbers.
SETTLE_S = 1.5


# The walk's bounds. One source of truth here too: `explore` defaults to
# them and foreman.py's --max-s/--max-steps import them, so the numbers live
# in this module and nowhere else. MAX_S is arithmetic rather than round --
# see `explore`'s docstring for what one press costs at the measured settle
# before touching it.
MAX_STEPS = 240
MAX_S = 900.0


def reset(dev, pkg: str, activity: str, settle_s: float = SETTLE_S,
          sleep=time.sleep) -> Screen:
    """Force-stop, relaunch, settle, capture. The device is left on the app's
    first screen so the next walk starts from the same place every time.

    `settle_s` defaults to SETTLE_S, the one source of truth `explore`
    settles with too; `sleep` is injectable so a test can own its clock.
    """
    dev.force_stop(pkg)
    if settle_s:
        sleep(settle_s)
    dev.launch(pkg, activity)
    if settle_s:
        sleep(settle_s)
    return capture_screen(dev, 0, pkg)

# The keys worth trying, in the family's key roles (guidelines.md section 1):
# Up/Down move, Left/Right switch tabs and filters, OK activates, Back goes up,
# Call is the primary global action, `*` the screen menu, `#` the secondary.
KEYS: tuple[tuple[str, int], ...] = (
    ("DOWN", KEYCODES["down"]),
    ("UP", KEYCODES["up"]),
    ("RIGHT", KEYCODES["right"]),
    ("LEFT", KEYCODES["left"]),
    ("OK", KEYCODES["ok"]),
    ("BACK", KEYCODES["back"]),
    ("STAR", KEYCODES["star"]),
    ("HASH", KEYCODES["pound"]),
    ("CALL", KEYCODES["call"]),
)
CODES: dict[str, int] = dict(KEYS)  # key name -> Android keycode, for replay


@dataclass(frozen=True)
class Step:
    """One key press: `key` pressed while the device showed the screen
    identified by `before_key` (display label `before`), reaching `after`
    (`screen`). before/after are display labels and may collide; the question
    "was this key pressed from that state?" is answered in identity space:
    `before_key` and `screen_key(screen)`.
    """
    key: str
    code: int
    before: str
    before_key: str
    after: str
    screen: Screen


@dataclass(frozen=True)
class Untried:
    """A state/key pair the walk never pressed: returning to the state did
    not reproduce its screen, so the press would have measured nothing.
    Recorded rather than swallowed — a walk that could not press a key
    neither measures it nor pretends it tried.
    """
    state: str    # screen_key of the state under test
    label: str    # its display label
    key: str      # the key that was not pressed
    landed: Screen | None   # the screen the return actually put the device
                            # on -- kept whole, its screenshot the evidence
                            # of where the app landed (never a nameless
                            # hash) -- or None when a device error cut the
                            # capture off before there was one
    reason: str


@dataclass(frozen=True)
class Walk:
    """What the walk saw, and what it could not do.

    `steps` is every press that happened, in identity space. `untried` is
    every state/key pair the walk intended to press and could not reach the
    state for, with the reason. A pair in neither list is explained by
    truncated/reason, which names what cut the walk off (a bound, or a
    device error) and how many such pairs it left behind. So "was this key
    tried from that state?" always has an answer here — never a silent gap.

    `unmeasured` is every capture that showed no app nodes: marked, kept
    (the screenshot is the evidence -- a crash dialog is evidence), and
    counted in the report as "screen identity unmeasured". Such a capture is
    not a state and never enters `states`.
    """
    steps: tuple[Step, ...]
    states: tuple[Screen, ...]
    distinct: tuple[str, ...]
    truncated: bool
    reason: str
    untried: tuple[Untried, ...]
    unmeasured: tuple[Screen, ...] = ()


def _return_to(dev, pkg: str, activity: str, path: tuple[str, ...],
               settle_s: float, sleep) -> Screen:
    """Put the device back on the screen first reached by pressing `path`
    from the first screen, and report the screen it lands on.

    The dumb way round: relaunch, then replay the recorded key events. Not a
    route model -- exactly the keys that were seen to reach this state, and
    nothing else. The returned screen is what lets the caller refuse to press
    a key against a screen the app failed to reproduce -- and it is kept
    whole (pixels and text included), so the refusal carries the evidence of
    where the app actually put the device. Its key is the view-hierarchy
    key, not the pixels, so a relaunch that reproduces the screen but not
    the exact frame (render jitter, the nav pill mid-animation) verifies as
    the same screen -- a mismatch is now real: the app put different content
    on screen, not merely a different frame of the same content.
    """
    here = reset(dev, pkg, activity, settle_s=settle_s, sleep=sleep)
    for name in path:
        dev.keyevent(CODES[name])
        if settle_s:
            sleep(settle_s)
    return here if not path else capture_screen(dev, 0, pkg)


def explore(dev, pkg: str, activity: str,
            max_steps: int = MAX_STEPS, max_s: float = MAX_S,
            settle_s: float = SETTLE_S,
            clock=time.monotonic, sleep=time.sleep) -> Walk:
    """Bounded breadth-first over key events, deduped by view hierarchy.

    Deliberately dumb: from each state try each key not yet tried from it, and
    queue any result whose key is new. There is no route model — the
    target list comes from sweep, and claiming to know the navigation would be
    the guess this design forbids.

    `settle_s` defaults to SETTLE_S = 1.5s, and that number is measured -- do
    not "optimise" it down without re-measuring. Captures at 0.3/0.6/1.2/2.5s
    after `am start`, across three relaunches of the Clock app: still
    different at 0.6s every time, stabilised by 1.2s at the latest, and at
    1.5s four relaunches gave one pixel hash. The old 0.6s default sat
    squarely in the race -- two captures of the *same* state landed on
    different frames. Settling was one problem; pixels were never identity.
    Measured again on Clock: seven captures of five real screens gave seven
    pixel hashes (render jitter, a focus highlight, the nav pill animating)
    and exactly five app-hierarchy hashes. Identity is the app's view
    hierarchy (see `capture_screen`); the settle stays 1.5s because a
    capture racing the render is still a wrong capture.

    `max_s` defaults to MAX_S = 900s, and that number is arithmetic, not
    round -- do not tune it down without pricing it. At the measured settle
    one press costs 1.5s, and because a press moves the device, nearly every
    press is preceded by _return_to: a relaunch (3s of settling in `reset`
    alone -- 1.5s before the launch, 1.5s after) plus a replay of up to N
    presses, each with its own 1.5s settle. Nine keys per state is ~14s of
    settling before any replay, and the replay compounds with the depth of
    the state. The 300s bound was priced for the old 0.6s settle and, at
    the measured one, truncates the walk before the state space is done:
    the Clock walk reached 4 of 6 declared routes and left 35 pairs untried,
    many of them only because the walk ran out of budget.

    A key press moves the device, so before each press the walk puts the
    device back on the state under test (_return_to) -- otherwise it would
    press a key from one screen and record it against another. Every key
    event counts toward max_steps, replays included, and a replay that
    spends the last of the budget stops the walk before the press it was
    returning for. If a replay does not reproduce the screen, the key is
    not pressed and not marked tried -- it goes into `Walk.untried` with the
    reason. A walk that could not press a key neither measures it nor
    pretends it tried.

    A capture that shows no app nodes is not a screen identity: it is marked
    unmeasured (Screen.key == ""), kept in `Walk.unmeasured` with its
    screenshot, and never enters `seen` -- a crash dialog, the launcher and
    a black frame must not become one confident state (see `hier_key`).

    A DeviceError mid-walk (the device unplugged, adb dead, the dump
    failing) does not lose the walk: the states, steps and screenshots
    already taken come back as a truncated Walk with `reason` naming the
    device error. The plan's "reached 5 of 9" applies to crashes the same as
    to bounds -- and the press whose capture died is reported in `untried`,
    never silently dropped.
    """
    start = clock()
    unmeasured: list[Screen] = []
    first = reset(dev, pkg, activity, settle_s=settle_s, sleep=sleep)
    here0 = screen_key(first)
    if not here0:
        # No app nodes in the first capture: there is no identity to explore
        # from and nothing any replay could verify against. Marked, not
        # guessed -- the capture is kept as the evidence it is (a crash
        # dialog, a permission prompt), and the walk reports that screen
        # identity was unmeasured rather than claiming zero screens.
        return Walk(steps=(), states=(), distinct=(), truncated=True,
                    reason="the first capture showed no app nodes: screen "
                           "identity unmeasured, so the walk had no state "
                           "to explore from",
                    untried=(), unmeasured=(first,))
    seen: dict[str, Screen] = {here0: first}
    # How each state was first reached, as the keys pressed from the first
    # screen. Not a route model: exactly what was pressed, replayed verbatim.
    paths: dict[str, tuple[str, ...]] = {here0: ()}
    # `tried` keys on the state's key, not its label: two different
    # screens may share a label, and skipping a key because a look-alike
    # already tried it would miss states. Labels are for humans; identity is
    # screen_key. A pair only enters it once its press has actually happened.
    tried: set[tuple[str, str]] = set()
    queue: list[str] = [here0]
    steps: list[Step] = []
    untried: list[Untried] = []
    truncated = False
    reason = ""
    at = here0  # the key the device is known to be showing
    sent = 0    # key events sent so far, replays included

    try:
        while queue:
            if sent >= max_steps:
                truncated, reason = True, f"step bound {max_steps} reached"
                break
            if clock() - start >= max_s:
                truncated, reason = True, f"time bound {max_s:.0f}s reached"
                break
            here_key = queue.pop(0)
            here = seen[here_key]
            for name, code in KEYS:
                if sent >= max_steps:
                    truncated, reason = True, f"step bound {max_steps} reached"
                    break
                if clock() - start >= max_s:
                    truncated, reason = True, f"time bound {max_s:.0f}s reached"
                    break
                if (here_key, name) in tried:
                    continue
                if at != here_key:
                    landed = _return_to(dev, pkg, activity, paths[here_key],
                                        settle_s, sleep)
                    at = screen_key(landed)
                    if not at:
                        unmeasured.append(landed)
                    sent += len(paths[here_key])
                    if at != here_key:
                        untried.append(Untried(
                            state=here_key, label=here.label, key=name,
                            landed=landed,
                            reason=("the return landed on a capture with no "
                                    "app nodes: screen identity unmeasured"
                                    if not at else
                                    "relaunch and replay did not reproduce "
                                    "the screen (usually settling: the capture "
                                    "racing the render, not navigation)")))
                        continue
                if sent >= max_steps:
                    # The replay can spend the budget; stop before the press it
                    # was returning for rather than run past the bound.
                    truncated, reason = True, f"step bound {max_steps} reached"
                    break
                dev.keyevent(code)
                tried.add((here_key, name))
                sent += 1
                if settle_s:
                    sleep(settle_s)
                try:
                    after = capture_screen(dev, sent, pkg)
                except DeviceError as exc:
                    # The press reached the device but its screen was never
                    # captured: its own recorded fact, never folded into the
                    # pairs the truncation left behind.
                    untried.append(Untried(
                        state=here_key, label=here.label, key=name,
                        landed=None,
                        reason=f"device error after the press: {exc}; its "
                               "screen was never captured"))
                    raise
                at = screen_key(after)
                steps.append(Step(key=name, code=code, before=here.label,
                                  before_key=here_key, after=after.label,
                                  screen=after))
                if not at:
                    # The press reached a screen with no app nodes: not an
                    # identity, never a state -- and the capture is kept,
                    # screenshot and all, as the evidence it is.
                    unmeasured.append(after)
                elif at not in seen:
                    seen[at] = after
                    paths[at] = paths[here_key] + (name,)
                    queue.append(at)
    except DeviceError as exc:
        # adb died mid-walk. The partial walk is the result, never the
        # casualty: what was already measured survives as a truncated Walk
        # naming the device error -- not a raw traceback over lost work.
        truncated, reason = True, f"device error: {exc}"

    return Walk(steps=tuple(steps), states=tuple(seen.values()),
                distinct=tuple(sorted(s.label for s in seen.values())),
                truncated=truncated,
                reason=_cost(truncated, reason, seen, tried, untried),
                untried=tuple(untried), unmeasured=tuple(unmeasured))


def _cost(truncated: bool, reason: str, seen: dict[str, Screen],
          tried: set[tuple[str, str]], untried: list[Untried]) -> str:
    """What the truncation cost, said where the reader will look for it.

    The reason names what cut the walk off *and* how many state/key pairs
    went untried because of it: the pairs over the states the walk had
    already discovered that are in neither list -- neither pressed (`tried`)
    nor refused for their own recorded reason (`untried`, which is a
    different fact: the app would not reproduce the screen, or the press's
    capture died). A reader must be able to tell "the app does not reach
    that screen" from "the walk was cut off", and the pairs on states the
    walk never discovered cannot be counted and are not claimed.
    """
    if not truncated:
        return reason
    refused = {(u.state, u.key) for u in untried}
    left = sum(1 for k in seen for name, _ in KEYS
               if (k, name) not in tried and (k, name) not in refused)
    return f"{reason}; {left} state/key pair(s) left untried"
