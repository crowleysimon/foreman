"""The only module in foreman that shells out to adb.

adb is injected as a path so this is testable without a device and without
faking Python imports. Everything above this module takes a Device and knows
nothing about Android.

Two exception types, deliberately distinct:
* DeviceError -- adb ran and said no. The command and its output are named.
* Refusal     -- a precondition said no, before anything happened.
"""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path


class DeviceError(Exception):
    """adb ran and failed. Names the command and its output."""


class Refusal(Exception):
    """A precondition said no. Nothing has been touched."""


def component_name(pkg: str, activity: str) -> str:
    """Build the `pkg/class` component `am start -n` wants, from any spelling
    a caller may pass.

    Why the rule, and why it must not be "simplified" away: Android reads a
    class with NO dot in `pkg/ClassName` as a class name that is already
    fully qualified. So `com.pkg/MainActivity` names the class `MainActivity`
    in the *empty* package -- "Error type 3", the activity does not exist --
    and yet `am start` still exits 0. The relative spelling is
    `pkg/.MainActivity`. Hence: a leading dot is already relative (as-is);
    any other dot means the caller passed a fully qualified class (as-is);
    a bare name gets the dot prefixed so Android resolves it inside `pkg`.
    """
    if activity.startswith("."):
        cls = activity          # relative: pkg/.MainActivity
    elif "." in activity:
        cls = activity          # qualified: pkg/com.pkg.MainActivity
    else:
        cls = "." + activity    # bare: no-dot would name the empty package
    return f"{pkg}/{cls}"


_RESUMED = re.compile(r"[\w.$]+/[\w.$]+")


def _resumed_component(dumpsys_activities: str) -> str:
    """The `pkg/class` named as the resumed activity in `dumpsys activity
    activities`, or "" when nothing names a component.

    The fact is spelled three ways in different sections and Android
    versions -- `topResumedActivity=`, `mResumedActivity:`, `ResumedActivity:`
    -- and right after `am start` only the last may be present (measured on
    emulator-5554). Prefix-anchored matching so a history line like
    `mLastResumedActivity` is never read as the foreground.
    """
    lines = [l.strip() for l in dumpsys_activities.splitlines()]
    for prefix in ("topResumedActivity", "mResumedActivity", "ResumedActivity"):
        for line in lines:
            if line.startswith(prefix):
                m = _RESUMED.search(line)
                if m:
                    return m.group(0)
    return ""


@dataclass(frozen=True)
class Device:
    serial: str
    adb: Path

    def _argv(self, *args: str) -> list[str]:
        return [str(self.adb), "-s", self.serial, *args]

    def run_bytes(self, *args: str, timeout: int = 60) -> bytes:
        try:
            p = subprocess.run(self._argv(*args), capture_output=True,
                               timeout=timeout)
        except FileNotFoundError:
            raise Refusal(f"adb not found at {self.adb}") from None
        except subprocess.TimeoutExpired:
            raise DeviceError(
                f"adb {' '.join(args)} timed out after {timeout}s"
            ) from None
        if p.returncode != 0:
            out = (p.stderr or p.stdout).decode("utf-8", "replace").strip()
            raise DeviceError(
                f"adb {' '.join(args)} exited {p.returncode}: {out[:200]}"
            )
        return p.stdout

    def run(self, *args: str, timeout: int = 60) -> str:
        return self.run_bytes(*args, timeout=timeout).decode("utf-8", "replace")

    def installed(self, pkg: str) -> bool:
        """True if pkg is installed; False when the platform answers absence.

        Absence is an answer (empty output, exit 0), not an error. An adb
        failure raises -- swallowing it here read device loss as "not
        installed", the exact confusion the install job must never make.

        The match is exact, per line: `package:{pkg}$`. `pm list packages
        <pkg>` filters by substring -- asking for `com.crowleysimon.clock`
        also lists `com.crowleysimon.clock2` -- so a substring test here
        answered True for a package that was not installed. That is the
        name-match pattern this family has been burned by, in the layer that
        is supposed to refuse first.
        """
        out = self.run_bytes("shell", "pm", "list", "packages", pkg)
        return re.search(rf"^package:{re.escape(pkg)}$",
                         out.decode("utf-8", "replace"),
                         re.MULTILINE) is not None

    def install(self, apk: Path) -> None:
        """`adb install -r <apk>`: replace the exact package the APK names.

        No `-d`, no other package. The timeout is generous because a first
        install of a debug build can take a while over USB. A refusal from
        the platform (a cross-signature upgrade, for one) raises
        DeviceError naming the command and adb's own words.
        """
        self.run("install", "-r", str(apk), timeout=300)

    def uninstall(self, pkg: str) -> None:
        """`adb uninstall <pkg>`: remove exactly the package named."""
        self.run("uninstall", pkg, timeout=120)

    def screencap(self) -> bytes:
        return self.run_bytes("exec-out", "screencap", "-p")

    def keyevent(self, code: int) -> None:
        self.run("shell", "input", "keyevent", str(code))

    def logcat(self, since: str | None = None) -> str:
        args = ["logcat", "-d"] if since is None else ["logcat", "-d", "-t", since]
        return self.run(*args, timeout=120)

    def uiautomator_text(self) -> str:
        self.run("shell", "uiautomator", "dump", "/sdcard/ui.xml")
        return self.run("shell", "cat", "/sdcard/ui.xml")

    def force_stop(self, pkg: str) -> None:
        self.run("shell", "am", "force-stop", pkg)

    def launch(self, pkg: str, activity: str) -> None:
        """Start pkg's activity and confirm it really came to the foreground.

        The confirmation is the point: `am start` exits 0 having started
        NOTHING when the component names a class that does not exist, so the
        exit code proves nothing and the screencap that follows would
        capture whatever was already on screen -- the walk would then explore
        a different app and report its gaps as this app's. Constraint 11
        (refuse, don't warn): a wrong foreground is a Refusal naming the
        component tried and what is actually resumed.
        """
        component = component_name(pkg, activity)
        self.run("shell", "am", "start", "-n", component)
        resumed = _resumed_component(
            self.run("shell", "dumpsys", "activity", "activities"))
        if not resumed.startswith(pkg + "/"):
            raise Refusal(
                f"launch refused: tried {component} but {pkg} is not in the "
                f"foreground -- resumed activity is {resumed or 'unknown'}")


def _probe(argv: list[str], adb: Path) -> subprocess.CompletedProcess:
    """Run a precondition check. A missing or hung adb is a Refusal."""
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        raise Refusal(f"adb not found at {adb}") from None
    except subprocess.TimeoutExpired:
        raise Refusal(f"adb at {adb} did not answer within 60s") from None


def connect(adb: Path, serial: str | None = None) -> Device:
    """A Device, or a Refusal. Never a half-connected handle."""
    adb = Path(adb)
    if not adb.is_file() or not os.access(adb, os.X_OK):
        raise Refusal(f"adb not found or not executable at {adb}")
    if serial is None:
        p = _probe([str(adb), "get-serialno"], adb)
        serial = p.stdout.strip()
        if p.returncode != 0 or not serial or serial == "unknown":
            # `unknown` is adb's sentinel, not a serial: `get-serialno`
            # prints it both with nothing attached and with several devices
            # attached (this machine: a handset alongside emulator-5554).
            # Treating it as a serial produced "no device attached for
            # serial unknown" -- a misleading diagnosis over two devices.
            raise Refusal(
                "no device serial to use: "
                + (p.stderr.strip()[:120]
                   or f"adb get-serialno returned {p.stdout.strip()!r}")
                + " -- nothing is attached, or several devices are: "
                  "pass --serial"
            )
    p = _probe([str(adb), "-s", serial, "get-state"], adb)
    if p.returncode != 0 or "device" not in p.stdout.strip():
        raise Refusal(
            f"no device attached for serial {serial}: "
            + (p.stderr.strip()[:120]
               or f"adb get-state returned {p.stdout.strip()!r}")
        )
    return Device(serial=serial, adb=adb)
