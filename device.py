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
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

EMU_W, EMU_H = 640, 960

# Single canonical keycode table for agent-driven keypad walks (framework KeyEvent).
# Digits are KEYCODE_0..9 = 7..16; T9's other roles: Call=5, Back=4,
# star=17, pound=18, D-pad=19..22, OK/center=23, space=62.
KEYCODES: dict[str, int] = {
    "0": 7, "1": 8, "2": 9, "3": 10, "4": 11,
    "5": 12, "6": 13, "7": 14, "8": 15, "9": 16,
    "star": 17, "pound": 18, "up": 19, "down": 20, "left": 21, "right": 22,
    "ok": 23, "call": 5, "back": 4, "space": 62, "home": 3, "del": 67,
}

# Lowercase alias table accepted by walkctl (preserves enter -> DPAD_CENTER).
KEY_ALIASES: dict[str, int] = {
    **KEYCODES,
    "hash": KEYCODES["pound"],
    "enter": KEYCODES["ok"],
    "center": KEYCODES["ok"],
    "dpad_up": KEYCODES["up"],
    "dpad_down": KEYCODES["down"],
    "dpad_left": KEYCODES["left"],
    "dpad_right": KEYCODES["right"],
    "dpad_center": KEYCODES["ok"],
    "escape": 111,
}

# Android KeyEvent constant names used by getevent keymaps and explore.
# Note: ENTER is KEYCODE_ENTER (66), distinct from walkctl's "enter" alias (23).
ANDROID_KEYCODES: dict[str, int] = {
    "DPAD_UP": KEYCODES["up"],
    "DPAD_DOWN": KEYCODES["down"],
    "DPAD_LEFT": KEYCODES["left"],
    "DPAD_RIGHT": KEYCODES["right"],
    "DPAD_CENTER": KEYCODES["ok"],
    "BACK": KEYCODES["back"],
    "ENTER": 66,
    "CALL": KEYCODES["call"],
    "ENDCALL": 6,
    "STAR": KEYCODES["star"],
    "HASH": KEYCODES["pound"],
    "VOLUME_UP": 24,
    "VOLUME_DOWN": 25,
    **{f"KEY_{d}": KEYCODES[d] for d in "0123456789"},
}

_BOUNDS_RE = re.compile(r"^\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]$")


@dataclass(frozen=True)
class UiNode:
    """One parsed `<node>` element from a uiautomator XML hierarchy dump."""
    pkg: str
    cls: str
    text: str
    desc: str
    res_id: str
    raw_bounds: str
    bounds: tuple[int, int, int, int] | None
    focused: bool
    selected: bool
    clickable: bool
    checkable: bool
    checked: bool

    @property
    def kind(self) -> str:
        return self.cls.rsplit(".", 1)[-1]

    @property
    def short_id(self) -> str:
        return self.res_id.split("/")[-1]


def parse_bounds(raw: str) -> tuple[int, int, int, int] | None:
    """Parse uiautomator `[x1,y1][x2,y2]` bounds, or None if invalid."""
    m = _BOUNDS_RE.fullmatch((raw or "").strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))


def slice_xml_hierarchy(xml_text: str) -> str | None:
    """Trim trailing uiautomator status lines after `</hierarchy>`, or None."""
    end = (xml_text or "").rfind("</hierarchy>")
    if end < 0:
        return None
    return xml_text[: end + len("</hierarchy>")]


def parse_xml_hierarchy(xml_text: str) -> ET.Element | None:
    """Parse a uiautomator XML dump into its root Element, or None if invalid."""
    sliced = slice_xml_hierarchy(xml_text)
    if sliced is None:
        return None
    try:
        return ET.fromstring(sliced)
    except ET.ParseError:
        return None


def parse_ui_nodes(xml_text: str) -> list[UiNode] | None:
    """Parse a uiautomator XML dump into structured `UiNode` dataclasses."""
    root = parse_xml_hierarchy(xml_text)
    if root is None:
        return None
    out: list[UiNode] = []
    for el in root.iter("node"):
        raw_b = el.get("bounds", "")
        out.append(UiNode(
            pkg=el.get("package", ""),
            cls=el.get("class", ""),
            text=el.get("text", ""),
            desc=el.get("content-desc", ""),
            res_id=el.get("resource-id", ""),
            raw_bounds=raw_b,
            bounds=parse_bounds(raw_b),
            focused=el.get("focused") == "true",
            selected=el.get("selected") == "true",
            clickable=el.get("clickable") == "true",
            checkable=el.get("checkable") == "true",
            checked=el.get("checked") == "true",
        ))
    return out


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

    parse_ui_nodes = staticmethod(parse_ui_nodes)

    def screencap(self, timeout: int = 60) -> bytes:
        return self.run_bytes("exec-out", "screencap", "-p", timeout=timeout)

    def keyevent(self, code: int, timeout: int = 60) -> None:
        self.run("shell", "input", "keyevent", str(code), timeout=timeout)

    def input_text(self, escaped: str, timeout: int = 15) -> None:
        self.run("shell", "input", "text", escaped, timeout=timeout)

    def logcat_clear(self, timeout: int = 10) -> None:
        self.run("logcat", "-c", timeout=timeout)

    def logcat_dump(self, *extra: str, timeout: int = 120) -> str:
        return self.run("logcat", "-d", *extra, timeout=timeout)

    def logcat(self, since: str | None = None) -> str:
        return self.logcat_dump() if since is None else self.logcat_dump("-t", since)

    def set_night_mode(self, enabled: bool, timeout: int = 10) -> None:
        self.run("shell", "cmd", "uimode", "night", "yes" if enabled else "no", timeout=timeout)

    def resolve_launcher_activity(self, pkg: str, timeout: int = 10) -> str:
        out = self.run(
            "shell", "cmd", "package", "resolve-activity", "--brief", pkg,
            timeout=timeout,
        )
        lines = [ln.strip() for ln in out.splitlines() if "/" in ln]
        return lines[-1] if lines else ""

    def launch_monkey(self, pkg: str, timeout: int = 15) -> None:
        self.run(
            "shell", "monkey", "-p", pkg,
            "-c", "android.intent.category.LAUNCHER", "1",
            timeout=timeout,
        )

    def uiautomator_text(self, timeout: int = 20) -> str:
        try:
            raw = self.run("exec-out", "uiautomator", "dump", "/dev/tty", timeout=timeout)
        except DeviceError as exc:
            if "timed out" in str(exc):
                raise
            raw = ""
        sliced = slice_xml_hierarchy(raw)
        if sliced is not None:
            return sliced
        # Remove any stale /sdcard/ui.xml before dumping so a failed dump can
        # never silently return an earlier screen.
        self.run("shell", "rm", "-f", "/sdcard/ui.xml", timeout=10)
        self.run("shell", "uiautomator", "dump", "/sdcard/ui.xml", timeout=timeout)
        raw2 = self.run("shell", "cat", "/sdcard/ui.xml", timeout=15)
        sliced2 = slice_xml_hierarchy(raw2)
        return sliced2 if sliced2 is not None else raw2

    def force_stop(self, pkg: str) -> None:
        self.run("shell", "am", "force-stop", pkg)

    def launch(
        self,
        pkg: str,
        activity: str,
        *,
        settle_attempts: int = 4,
        settle_delay_s: float = 0.5,
    ) -> None:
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
        self.run("shell", "am", "start", "-W", "-n", component)
        resumed = ""
        attempts = max(1, int(settle_attempts))
        for attempt in range(attempts):
            resumed = _resumed_component(
                self.run("shell", "dumpsys", "activity", "activities"))
            if resumed.startswith(pkg + "/"):
                return
            if attempt + 1 < attempts and settle_delay_s > 0:
                time.sleep(settle_delay_s)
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
