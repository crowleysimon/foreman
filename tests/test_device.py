"""The adb surface, tested against a fake adb script.

adb is injected as a path so nothing here needs a device. The fake prints
what a real adb would, and the assertions are about what Device does with it.
"""
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import device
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
elif args[:2] == ["shell", "rm"]:
    pass
elif args[:2] == ["shell", "cat"]:
    print('<node text="NowPlaying" />')
elif args[:2] == ["shell", "cmd"]:
    pass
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
        self.addCleanup(shutil.rmtree, self.dir, True)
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
                    any(c == f"-s EM1 shell am start -W -n {want}"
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

    def test_canonical_constants_and_key_tables(self):
        self.assertEqual((device.EMU_W, device.EMU_H), (640, 960))
        self.assertEqual(device.KEYCODES["down"], 20)
        self.assertEqual(device.KEYCODES["ok"], 23)
        self.assertEqual(device.KEYCODES["pound"], 18)
        self.assertEqual(device.KEY_ALIASES["hash"], 18)
        self.assertEqual(device.KEY_ALIASES["enter"], 23)
        self.assertEqual(device.KEY_ALIASES["escape"], 111)
        self.assertEqual(device.ANDROID_KEYCODES["ENTER"], 66)
        self.assertEqual(device.ANDROID_KEYCODES["HASH"], 18)
        self.assertEqual(device.ANDROID_KEYCODES["KEY_2"], 9)

    def test_device_helper_methods_emit_expected_adb_commands(self):
        d = connect(self.adb, "EM1")
        d.input_text("hello%sworld")
        d.logcat_clear()
        self.assertIn("ActivityManager", d.logcat_dump())
        d.set_night_mode(True)
        d.set_night_mode(False)
        calls = self.calls()
        self.assertIn("-s EM1 shell input text hello%sworld", calls)
        self.assertIn("-s EM1 logcat -c", calls)
        self.assertIn("-s EM1 logcat -d", calls)
        self.assertIn("-s EM1 shell cmd uimode night yes", calls)
        self.assertIn("-s EM1 shell cmd uimode night no", calls)

    def test_launch_retries_dumpsys_until_foreground_settles(self):
        d = Device(serial="EM1", adb=self.adb)
        responses = [
            "  topResumedActivity=ActivityRecord{a u0 com.android.launcher3/.Launcher t1}",
            "  ResumedActivity: ActivityRecord{b u0 com.crowleysimon.clock/.MainActivity t2}",
        ]
        seen = []

        def fake_run(*args, timeout=60):
            seen.append(args)
            if args[:3] == ("shell", "dumpsys", "activity"):
                return responses.pop(0)
            return ""

        with mock.patch.object(Device, "run", side_effect=fake_run), \
                mock.patch("device.time.sleep") as sleep_mock:
            d.launch("com.crowleysimon.clock", "MainActivity")

        self.assertEqual(seen[0], ("shell", "am", "start", "-W", "-n", "com.crowleysimon.clock/.MainActivity"))
        self.assertEqual(sum(1 for a in seen if a[:3] == ("shell", "dumpsys", "activity")), 2)
        sleep_mock.assert_called_once()

    def test_uiautomator_text_prefers_dev_tty_and_trims_status_line(self):
        d = Device(serial="EM1", adb=self.adb)
        xml = '<hierarchy><node text="Home" package="p" /></hierarchy>UI hierchary dumped to: /dev/tty\n'
        seen = []

        def fake_run(*args, timeout=60):
            seen.append(args)
            if args == ("exec-out", "uiautomator", "dump", "/dev/tty"):
                return xml
            raise AssertionError(f"unexpected fallback call: {args}")

        with mock.patch.object(Device, "run", side_effect=fake_run):
            out = d.uiautomator_text()

        self.assertEqual(out, '<hierarchy><node text="Home" package="p" /></hierarchy>')
        self.assertEqual(seen, [("exec-out", "uiautomator", "dump", "/dev/tty")])

    def test_uiautomator_text_removes_stale_sdcard_xml_before_fallback_dump(self):
        d = Device(serial="EM1", adb=self.adb)
        seen = []

        def fake_run(*args, timeout=60):
            seen.append(args)
            if args == ("exec-out", "uiautomator", "dump", "/dev/tty"):
                return "ERROR: could not open /dev/tty"
            if args == ("shell", "rm", "-f", "/sdcard/ui.xml"):
                return ""
            if args == ("shell", "uiautomator", "dump", "/sdcard/ui.xml"):
                return "UI hierchary dumped to: /sdcard/ui.xml"
            if args == ("shell", "cat", "/sdcard/ui.xml"):
                return '<hierarchy><node text="Fresh" package="p" /></hierarchy>\n'
            raise AssertionError(f"unexpected call: {args}")

        with mock.patch.object(Device, "run", side_effect=fake_run):
            out = d.uiautomator_text()

        self.assertEqual(out, '<hierarchy><node text="Fresh" package="p" /></hierarchy>')
        rm_idx = seen.index(("shell", "rm", "-f", "/sdcard/ui.xml"))
        dump_idx = seen.index(("shell", "uiautomator", "dump", "/sdcard/ui.xml"))
        cat_idx = seen.index(("shell", "cat", "/sdcard/ui.xml"))
        self.assertLess(rm_idx, dump_idx)
        self.assertLess(dump_idx, cat_idx)

    def test_uiautomator_text_does_not_return_stale_xml_when_rm_or_dump_fails(self):
        d = Device(serial="EM1", adb=self.adb)

        def fail_rm(*args, timeout=60):
            if args == ("exec-out", "uiautomator", "dump", "/dev/tty"):
                raise DeviceError("no tty")
            if args == ("shell", "rm", "-f", "/sdcard/ui.xml"):
                raise DeviceError("read-only filesystem")
            raise AssertionError(f"must not read stale xml after rm failure: {args}")

        with mock.patch.object(Device, "run", side_effect=fail_rm):
            with self.assertRaises(DeviceError):
                d.uiautomator_text()

        def fail_dump(*args, timeout=60):
            if args == ("exec-out", "uiautomator", "dump", "/dev/tty"):
                raise DeviceError("no tty")
            if args == ("shell", "rm", "-f", "/sdcard/ui.xml"):
                return ""
            if args == ("shell", "uiautomator", "dump", "/sdcard/ui.xml"):
                raise DeviceError("dump failed")
            raise AssertionError(f"must not cat after dump failure: {args}")

        with mock.patch.object(Device, "run", side_effect=fail_dump):
            with self.assertRaises(DeviceError):
                d.uiautomator_text()

    def test_parse_ui_nodes_extracts_structured_fields_and_rejects_malformed(self):
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<hierarchy rotation="0">'
            '<node package="com.example" class="android.widget.CheckBox" '
            'text="Alerts" content-desc="Toggle alerts" resource-id="id/alerts" '
            'bounds="[10,20][300,80]" focused="true" selected="false" '
            'clickable="true" checkable="true" checked="true" />'
            '</hierarchy>UI hierchary dumped to: /dev/tty\n'
        )
        nodes = Device.parse_ui_nodes(xml)
        self.assertIsNotNone(nodes)
        self.assertEqual(len(nodes), 1)
        n = nodes[0]
        self.assertEqual(n.pkg, "com.example")
        self.assertEqual(n.kind, "CheckBox")
        self.assertEqual(n.text, "Alerts")
        self.assertEqual(n.desc, "Toggle alerts")
        self.assertEqual(n.short_id, "alerts")
        self.assertEqual(n.raw_bounds, "[10,20][300,80]")
        self.assertEqual(n.bounds, (10, 20, 300, 80))
        self.assertTrue(n.focused)
        self.assertFalse(n.selected)
        self.assertTrue(n.clickable)
        self.assertTrue(n.checkable)
        self.assertTrue(n.checked)

        self.assertIsNone(Device.parse_ui_nodes("<hierarchy><node"))
        self.assertIsNone(Device.parse_ui_nodes("<hierarchy><bad></hierarchy>"))
