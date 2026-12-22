"""Seeded property-based keypad UI fuzzer (Bombadil-style invariant testing).

Drives a target Android app on an emulator or device using randomized hardware
keypad sequences (D-pad, OK, Back, Call, `*`, `#`, digits) from a reproducible
seed and asserts universal keypad invariants at regular checkpoints:
1. No crash or ANR (`FATAL EXCEPTION`, `ANR in`) in logcat.
2. App does not vanish unexpectedly after non-Back keypresses (clean relaunch
   recovery verified if `back` exits from root).
3. UI hierarchy dump remains non-empty and parseable XML.
"""
from __future__ import annotations

import contextlib
import random
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Sequence

import device
import emu_gate
import emulator

_CRASH_RE = re.compile(r"(?:FATAL EXCEPTION|ANR in |Process: .* has died|SIGSEGV)", re.IGNORECASE)

# Weighted keypad distribution emphasizing D-pad & softkey navigation
DEFAULT_KEY_WEIGHTS: tuple[tuple[str, int], ...] = (
    ("down", 18),
    ("up", 14),
    ("ok", 14),
    ("right", 8),
    ("left", 8),
    ("back", 12),
    ("pound", 7),
    ("star", 7),
    ("call", 4),
    ("1", 2),
    ("2", 2),
    ("5", 2),
    ("del", 2),
)


@dataclass(frozen=True)
class FuzzViolation:
    step: int
    rule_id: str
    last_key: str
    detail: str


@dataclass(frozen=True)
class FuzzReport:
    passed: bool
    seed: int
    steps_run: int
    keys_sent: tuple[str, ...]
    violations: tuple[FuzzViolation, ...]
    summary: str


def _pick_key(rng: random.Random, weights: Sequence[tuple[str, int]]) -> str:
    keys = [k for k, _ in weights]
    wts = [w for _, w in weights]
    return rng.choices(keys, weights=wts, k=1)[0]


def _send_key(dev, key_name: str) -> None:
    code = device.KEYCODES.get(key_name)
    if code is None:
        raise ValueError(f"unknown keypad key: {key_name!r}")
    dev.run("shell", "input", "keyevent", str(code))


def _check_logcat_crash(dev, pkg: str) -> str:
    try:
        out = dev.run("logcat", "-d", "-v", "brief", "*:E")
    except Exception:  # noqa: BLE001
        return ""
    for line in (out or "").splitlines():
        if _CRASH_RE.search(line) and (not pkg or pkg in line or "FATAL EXCEPTION" in line or "ANR in" in line):
            return line.strip()[:240]
    return ""


def _foreground_package(dev) -> str:
    try:
        out = dev.run("shell", "dumpsys", "window", "windows")
    except Exception:  # noqa: BLE001
        return ""
    for line in (out or "").splitlines():
        if "mCurrentFocus" in line or "mFocusedApp" in line:
            m = re.search(r"([a-zA-Z0-9_.]+)/", line)
            if m:
                return m.group(1)
    return ""


def _valid_ui_xml(dev) -> tuple[bool, str]:
    try:
        xml_text = dev.uiautomator_text()
    except Exception as exc:  # noqa: BLE001
        return False, f"uiautomator dump failed: {exc}"[:200]
    if not xml_text or not xml_text.strip():
        return False, "empty UI hierarchy XML"
    root = device.parse_xml_hierarchy(xml_text)
    if root is None:
        sliced = device.slice_xml_hierarchy(xml_text)
        if sliced is None:
            return False, "malformed UI hierarchy XML: missing </hierarchy>"
        try:
            ET.fromstring(sliced)
        except ET.ParseError as exc:
            return False, f"malformed UI hierarchy XML: {exc}"[:200]
        return False, "malformed UI hierarchy XML"
    if not list(root):
        return False, "UI hierarchy contains zero nodes"
    return True, ""


def _launch_app(dev, pkg: str, activity: str = "") -> None:
    if activity:
        comp = activity if "/" in activity else device.component_name(pkg, activity)
        dev.run("shell", "am", "start", "-W", "-n", comp)
    else:
        dev.run("shell", "monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1")


def run_fuzz(
    dev,
    pkg: str,
    *,
    activity: str = "",
    steps: int = 40,
    seed: int = 1,
    check_every: int = 5,
    settle_s: float = 0.15,
    key_weights: Sequence[tuple[str, int]] = DEFAULT_KEY_WEIGHTS,
) -> FuzzReport:
    """Run a seeded property-based keypad fuzz walk against `pkg` on `dev`."""
    rng = random.Random(seed)
    total_steps = max(1, int(steps))
    interval = max(1, int(check_every))
    serial = getattr(dev, "serial", "") or ""
    lease_cm = (
        emu_gate.acquire_emulator_lease(serial, f"fuzz:{pkg}", blocking=False)
        if serial == emulator.EMU_SERIAL
        else contextlib.nullcontext()
    )

    with lease_cm:
        try:
            dev.run("logcat", "-c")
        except Exception:  # noqa: BLE001
            pass
        _launch_app(dev, pkg, activity)

        keys_sent: list[str] = []
        violations: list[FuzzViolation] = []

        for step in range(1, total_steps + 1):
            key = _pick_key(rng, key_weights)
            keys_sent.append(key)
            _send_key(dev, key)
            if settle_s > 0:
                time.sleep(settle_s)

            if step % interval != 0 and step != total_steps:
                continue

            crash = _check_logcat_crash(dev, pkg)
            if crash:
                violations.append(FuzzViolation(
                    step=step, rule_id="no-crash-or-anr", last_key=key, detail=crash,
                ))
                break

            fg = _foreground_package(dev)
            if fg and fg != pkg:
                if key == "back":
                    # Back from root is allowed; verify clean relaunch recovery
                    _launch_app(dev, pkg, activity)
                    if settle_s > 0:
                        time.sleep(settle_s)
                    crash_after = _check_logcat_crash(dev, pkg)
                    if crash_after:
                        violations.append(FuzzViolation(
                            step=step, rule_id="relaunch-crash", last_key=key, detail=crash_after,
                        ))
                        break
                else:
                    violations.append(FuzzViolation(
                        step=step,
                        rule_id="unexpected-exit",
                        last_key=key,
                        detail=f"app {pkg} lost foreground to {fg} after non-Back key `{key}`",
                    ))
                    break

            ok_xml, xml_err = _valid_ui_xml(dev)
            if not ok_xml:
                violations.append(FuzzViolation(
                    step=step, rule_id="valid-ui-hierarchy", last_key=key, detail=xml_err,
                ))
                break

    passed = not violations
    if passed:
        summary = f"fuzz passed ({len(keys_sent)} keypad steps, seed={seed})"
    else:
        v = violations[0]
        summary = f"fuzz failed at step {v.step} (seed={seed}, key={v.last_key}): [{v.rule_id}] {v.detail}"
    return FuzzReport(
        passed=passed,
        seed=seed,
        steps_run=len(keys_sent),
        keys_sent=tuple(keys_sent),
        violations=tuple(violations),
        summary=summary[:300],
    )
