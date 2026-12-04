"""The adb surface, tested against a fake adb script.

adb is injected as a path so nothing here needs a device. The fake prints
what a real adb would, and the assertions are about what Device does with it.
"""
import os
import stat
import tempfile
import unittest
from pathlib import Path

from device import Device, DeviceError, Refusal, connect

FAKE_ADB = """#!/usr/bin/env python3
import sys
args = sys.argv[1:]
log = open({log!r}, "a")
log.write(" ".join(args) + "\\n"); log.close()
if args[:2] == ["-s", "EM1"]:
    args = args[2:]
if args[:1] == ["get-state"]:
    print("device")
elif args[:1] == ["get-serialno"]:
    s = {serialno!r}
    if s == "__FAIL__":
        sys.exit(1)
    print(s)
elif args[:2] == ["shell", "pm"]:
    if "com.crowleysimon.clock" in args:
        print("package:com.crowleysimon.clock")
    # absent: empty output, exit 0 — what the platform does. A non-zero
    # exit here is an adb failure, which installed() must not swallow.
elif args[:1] == ["exec-out"]:
    sys.stdout.buffer.write(b"\\x89PNG-fake")
elif args[:1] == ["logcat"]:
    print("--------- beginning of main")
    print("09-30 10:00:01 I/ActivityManager: start")
elif args[:2] == ["shell", "uiautomator"]:
    print("UI hierchary dumped to: /sdcard/ui.xml")
elif args[:2] == ["shell", "cat"]:
    print('<node text="NowPlaying" />')
elif args[:2] == ["shell", "input"]:
    pass
elif args[:2] == ["shell", "am"]:
    pass
elif args[:2] == ["shell", "dumpsys"]:
    print({dumpsys!r})
elif args[:1] == ["install"]:
    print("Success")
elif args[:1] == ["uninstall"]:
    print("Success")
else:
    print("fake adb: unhandled " + " ".join(args), file=sys.stderr)
    sys.exit(3)
"""

# What the fake reports as the resumed activity when nothing went wrong.
FOREGROUND_OK = "com.crowleysimon.clock/.MainActivity"
DUMPSYS_TOP = "  topResumedActivity=ActivityRecord{abc u0 %s t1}" % FOREGROUND_OK

# A fake that emulates `pm`'s substring filter: asking for
# com.crowleysimon.clock lists only the clock2 package.
PREFIX_ADB = """#!/usr/bin/env python3
import sys
if "get-state" in sys.argv:
    print("device")
else:
    print("package:com.crowleysimon.clock2")
"""

# `install` says no the way the real adb does: a Failure line and a non-zero
# exit. The cross-key upgrade refusal is the one this feature exists to
# surface verbatim rather than swallow.
INSTALL_FAIL_ADB = """#!/usr/bin/env python3
import sys
if "get-state" in sys.argv:
    print("device")
elif "install" in sys.argv:
    print("Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]", file=sys.stderr)
    sys.exit(1)
else:
    sys.exit(3)
"""

# `pm` failing while adb itself is fine: a device mid-death. installed()
# must raise, never answer "absent".
PM_FAIL_ADB = """#!/usr/bin/env python3
import sys
if "get-state" in sys.argv:
    print("device")
else:
    sys.exit(1)
"""


class FakeDeviceTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.log = self.dir / "adb.log"
        self.adb = self.dir / "adb"
        self.write_fake()

    def write_fake(self, dumpsys: str = DUMPSYS_TOP, serialno: str = "EM1"):
        self.adb.write_text(FAKE_ADB.format(log=str(self.log),
                                            dumpsys=dumpsys,
                                            serialno=serialno))
        self.adb.chmod(self.adb.stat().st_mode | stat.S_IEXEC)

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_connect_returns_a_device_when_one_answers(self):
        d = connect(self.adb, "EM1")
        self.assertEqual(d.serial, "EM1")
        auto = connect(self.adb)
        self.assertEqual(auto.serial, "EM1")

    def test_run_returns_stdout(self):
        d = connect(self.adb, "EM1")
        self.assertIn("ActivityManager", d.logcat())

    def test_screencap_returns_bytes(self):
        d = connect(self.adb, "EM1")
        self.assertTrue(d.screencap().startswith(b"\x89PNG"))

    def test_a_failing_command_raises_naming_the_command(self):
        d = connect(self.adb, "EM1")
        with self.assertRaises(DeviceError) as ctx:
            d.run("shell", "ams", "dump")     # the fake does not handle this
        self.assertIn("ams", str(ctx.exception))

    def test_keyevent_sends_the_numeric_code(self):
        d = connect(self.adb, "EM1")
        d.keyevent(20)
        self.assertTrue(any("input keyevent 20" in c for c in self.calls()))

    def test_install_replaces_the_named_apk(self):
        d = connect(self.adb, "EM1")
        d.install(Path("/tmp/app-debug.apk"))
        self.assertIn("-s EM1 install -r /tmp/app-debug.apk", self.calls())

    def test_uninstall_names_the_package(self):
        d = connect(self.adb, "EM1")
        d.uninstall("com.crowleysimon.clock.debug")
        self.assertIn("-s EM1 uninstall com.crowleysimon.clock.debug",
                      self.calls())

    def test_a_failed_install_raises_naming_the_command_and_adbs_words(self):
        adb = self.dir / "adb-install-fail"
        adb.write_text(INSTALL_FAIL_ADB)
        adb.chmod(adb.stat().st_mode | stat.S_IEXEC)
        d = connect(adb, "EM1")
        with self.assertRaises(DeviceError) as ctx:
            d.install(Path("/tmp/app-debug.apk"))
        self.assertIn("install", str(ctx.exception))
        self.assertIn("INSTALL_FAILED_UPDATE_INCOMPATIBLE", str(ctx.exception))

    def test_a_failing_package_list_is_an_error_not_absence(self):
        """Only an answered query may read as absence. Swallowing the adb
        failure here was how device loss became "not installed, skipped" in
        the install job."""
        adb = self.dir / "adb-pm-fail"
        adb.write_text(PM_FAIL_ADB)
        adb.chmod(adb.stat().st_mode | stat.S_IEXEC)
        d = connect(adb, "EM1")
        with self.assertRaises(DeviceError):
            d.installed("com.crowleysimon.clock")

    def test_installed_checks_the_package(self):
        d = connect(self.adb, "EM1")
        self.assertTrue(d.installed("com.crowleysimon.clock"))
        self.assertFalse(d.installed("com.no.such"))

    def test_installed_matches_the_package_name_exactly(self):
        """`pm list packages <pkg>` filters by substring: asking for
        `com.crowleysimon.clock` also lists `com.crowleysimon.clock2`. A
        substring test here is the name-match pattern this family has been
        burned by, in the layer that is supposed to refuse first --
        installed("com.crowleysimon.clock") said True over clock2 alone.
        One `package:{pkg}$` match per line, nothing looser.
        """
        adb = self.dir / "adb-prefix"
        adb.write_text(PREFIX_ADB)
        adb.chmod(adb.stat().st_mode | stat.S_IEXEC)
        d = connect(adb, "EM1")
        self.assertTrue(d.installed("com.crowleysimon.clock2"))
        self.assertFalse(d.installed("com.crowleysimon.clock"))

    def test_the_unknown_sentinel_is_no_answer(self):
        """adb's `get-serialno` prints `unknown` both with nothing attached
        and with several devices attached -- this machine runs a handset
        alongside emulator-5554. `unknown` is no serial: treating it as one
        produced "no device attached for serial unknown", a misleading
        diagnosis over two attached devices."""
        self.write_fake(serialno="unknown")
        with self.assertRaises(Refusal) as ctx:
            connect(self.adb)
        msg = str(ctx.exception)
        self.assertIn("--serial", msg)
        self.assertIn("unknown", msg)
        self.assertNotIn("serial unknown", msg)

    def test_a_failing_get_serialno_is_a_refusal(self):
        """The deferred get-serialno failure path: adb exits non-zero or
        answers nothing at all -- a named refusal, never a crash and never a
        serial invented out of an empty answer."""
        self.write_fake(serialno="__FAIL__")
        with self.assertRaises(Refusal) as ctx:
            connect(self.adb)
        self.assertIn("no device", str(ctx.exception))

    def test_launch_names_the_component(self):
        d = connect(self.adb, "EM1")
        d.launch("com.crowleysimon.clock", "MainActivity")
        self.assertTrue(any("am start" in c and "MainActivity" in c
                            for c in self.calls()))

    def test_the_component_is_built_for_every_caller_spelling(self):
        """`am start -n pkg/ClassName` with a class that has no dot is read by
        Android as already fully qualified -- `MainActivity` in the *empty*
        package -- so it starts nothing and still exits 0. All three spellings
        callers use must build a component Android will actually start.
        """
        d = connect(self.adb, "EM1")
        cases = (
            ("MainActivity", "com.crowleysimon.clock/.MainActivity"),
            (".MainActivity", "com.crowleysimon.clock/.MainActivity"),
            ("com.crowleysimon.clock.MainActivity",
             "com.crowleysimon.clock/com.crowleysimon.clock.MainActivity"),
        )
        for passed, want in cases:
            with self.subTest(passed=passed):
                self.log.unlink(missing_ok=True)
                d.launch("com.crowleysimon.clock", passed)
                self.assertTrue(
                    any(c == f"-s EM1 shell am start -n {want}"
                        for c in self.calls()), self.calls())

    def test_launch_refuses_when_the_app_does_not_come_to_the_foreground(self):
        """`am start` exits 0 having started nothing, so the exit code proves
        nothing -- the resumed activity is the proof. A launch that leaves
        another app on top is a Refusal (constraint 11 -- refuse, don't warn)
        naming both ends: the component tried, and what is actually resumed.
        """
        self.write_fake(dumpsys="  topResumedActivity=ActivityRecord"
                               "{abc u0 com.android.launcher3/.Launcher t1}")
        d = connect(self.adb, "EM1")
        with self.assertRaises(Refusal) as ctx:
            d.launch("com.crowleysimon.clock", "MainActivity")
        msg = str(ctx.exception)
        self.assertIn("com.crowleysimon.clock/.MainActivity", msg)
        self.assertIn("com.android.launcher3/.Launcher", msg)

    def test_the_resumed_activity_is_read_whatever_the_dumpsys_spelling(self):
        """Measured on emulator-5554: right after `am start` the dump names
        the resumed activity as `ResumedActivity:` -- no topResumedActivity
        line at all. Reading only the `topResumedActivity` spelling refused a
        launch that had in fact worked, so every spelling must be read.
        """
        self.write_fake(dumpsys="  ResumedActivity: ActivityRecord"
                               "{abc u0 %s t1}" % FOREGROUND_OK)
        d = connect(self.adb, "EM1")
        d.launch("com.crowleysimon.clock", "MainActivity")  # no refusal
        self.write_fake(dumpsys="  ResumedActivity: ActivityRecord"
                               "{abc u0 com.android.launcher3/.Launcher t1}")
        with self.assertRaises(Refusal):
            d.launch("com.crowleysimon.clock", "MainActivity")

    def test_uiautomator_text_returns_the_screen_text(self):
        d = connect(self.adb, "EM1")
        self.assertIn("NowPlaying", d.uiautomator_text())

    def test_no_device_is_a_refusal_not_an_error(self):
        """Review Focus: refuse, don't warn."""
        empty = self.dir / "no-adb"
        empty.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(1)\n")
        empty.chmod(empty.stat().st_mode | stat.S_IEXEC)
        with self.assertRaises(Refusal):
            connect(empty, "EM1")

    def test_the_serial_is_passed_to_every_command(self):
        d = connect(self.adb, "EM1")
        d.logcat()
        d.screencap()
        d.keyevent(20)
        d.installed("com.crowleysimon.clock")
        d.installed("com.no.such")
        d.launch("com.crowleysimon.clock", "MainActivity")
        d.force_stop("com.crowleysimon.clock")
        d.uiautomator_text()
        calls = self.calls()
        self.assertTrue(calls, "expected adb to have been called at all")
        self.assertTrue(all(c.startswith("-s EM1") for c in calls), calls)
