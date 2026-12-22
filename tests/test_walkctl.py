"""Unit tests for the keypad-only walkctl driver (`walkctl.py`)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import signal
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import bundle
import checker
import device
from device import Device, DeviceError, Refusal
import walkctl


def _png_bytes(w: int = 640, h: int = 960) -> bytes:
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + ihdr
        + b"\x00\x00\x00\x00"
        + struct.pack(">I", 0)
        + b"IEND\xaeB`\x82"
    )


class _FakeWalkDevice:
    """In-memory Device stub recording all ADB interactions from walkctl."""

    def __init__(self, xml: str, png: bytes | None = None):
        self.xml = xml
        self.png = png if png is not None else _png_bytes(640, 960)
        self.calls: list[tuple] = []
        self.logcat_text = "I ActivityManager: Displayed com.crowleysimon.clock.debug\n"
        self.fail_on: dict[str, Exception] = {}

    def _maybe_fail(self, op: str) -> None:
        exc = self.fail_on.get(op)
        if exc is not None:
            raise exc

    def run(self, *args: str, timeout: int = 60) -> str:
        self.calls.append(("run", args))
        if args[:3] == ("shell", "cmd", "package"):
            return "com.crowleysimon.clock.debug/.MainActivity\n"
        if args[:3] == ("shell", "am", "start"):
            self._maybe_fail("am_start")
        return ""

    def uiautomator_text(self, timeout: int = 20) -> str:
        self.calls.append(("uiautomator_text",))
        return self.xml

    def screencap(self, timeout: int = 60) -> bytes:
        self.calls.append(("screencap",))
        self._maybe_fail("screencap")
        return self.png

    def keyevent(self, code: int, timeout: int = 60) -> None:
        self.calls.append(("keyevent", code))
        self._maybe_fail("keyevent")

    def input_text(self, escaped: str, timeout: int = 15) -> None:
        self.calls.append(("input_text", escaped))
        self._maybe_fail("input_text")

    def logcat_clear(self, timeout: int = 10) -> None:
        self.calls.append(("logcat_clear",))

    def logcat_dump(self, *extra: str, timeout: int = 120) -> str:
        self.calls.append(("logcat_dump", extra))
        return self.logcat_text

    def set_night_mode(self, enabled: bool, timeout: int = 10) -> None:
        self.calls.append(("set_night_mode", enabled))
        self._maybe_fail(f"night_{enabled}")

    def resolve_launcher_activity(self, pkg: str, timeout: int = 10) -> str:
        self.calls.append(("resolve_launcher_activity", pkg))
        return f"{pkg}/.MainActivity"

    def launch_monkey(self, pkg: str, timeout: int = 15) -> None:
        self.calls.append(("launch_monkey", pkg))


class WalkctlTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.out = self.tmp / "autoland-Clock-1"
        self.sample_xml = (
            '<hierarchy>'
            '<node text="Clock" package="com.crowleysimon.clock.debug" bounds="[0,0][640,960]" />'
            '</hierarchy>'
        )

    def test_summarize_xml_produces_compact_focused_and_tt9_summary(self):
        xml = (
            '<hierarchy>'
            '<node text="" package="com.crowleysimon.clock.debug" bounds="[0,0][640,960]">'
            '<node text="Alarms" resource-id="id/screen-header" package="com.crowleysimon.clock.debug" bounds="[0,48][640,120]" />'
            '<node text="07:30 Daily" focused="true" package="com.crowleysimon.clock.debug" bounds="[0,130][640,210]" />'
            '</node>'
            '<node text="abc" package="io.github.sspanak.tt9" bounds="[0,680][640,960]" />'
            '</hierarchy>UI hierchary dumped to: /dev/tty\n'
        )
        summary = walkctl.summarize_xml(xml, "com.crowleysimon.clock.debug")
        self.assertIn("pkg=com.crowleysimon.clock.debug", summary)
        self.assertIn("tt9=up", summary)
        self.assertIn("'07:30 Daily' [FOCUSED]", summary)
        self.assertLess(len(summary), 400)

    def test_full_walk_produces_checker_valid_bundle_and_monotonic_keys(self):
        dev = _FakeWalkDevice(self.sample_xml, _png_bytes(640, 960))
        with patch.object(walkctl, "_device", return_value=dev), \
                patch.object(bundle, "write_bundle", wraps=bundle.write_bundle) as wb_spy:
            self.assertEqual(walkctl.main([
                "init", "--out", str(self.out), "--app", "Clock",
                "--pkg", "com.crowleysimon.clock.debug", "--sha", "abc1234",
                "--delay", "0",
            ]), 0)
            self.assertEqual(walkctl.main([
                "press", "--out", str(self.out), "--delay", "0", "down", "ok", "hash",
            ]), 0)
            self.assertEqual(walkctl.main([
                "capture", "--out", str(self.out), "home", "--note", "Home focused",
            ]), 0)
            self.assertEqual(walkctl.main([
                "finish", "--out", str(self.out),
            ]), 0)

        wb_spy.assert_called_once()
        # Night mode reset on init and finish
        self.assertEqual(dev.calls[0], ("set_night_mode", False))
        self.assertIn(("set_night_mode", False), dev.calls[1:])
        self.assertFalse(hasattr(walkctl, "_adb_run"))
        self.assertIs(walkctl.KEY_ALIASES, device.KEY_ALIASES)

        # Verify bundle passes checker.check_bundle cleanly
        rep = checker.check_bundle(
            self.out, "com.crowleysimon.clock.debug", "com.crowleysimon.clock",
            [("geometry", True, "ok")],
        )
        self.assertTrue(rep.passed, rep.findings)
        self.assertEqual(rep.screens_checked, 1)

        # Verify monotonic keys.ndjson with expected hardware keycodes
        events = [json.loads(ln) for ln in (self.out / "keys.ndjson").read_text().splitlines() if ln.strip()]
        self.assertEqual([e["keyCode"] for e in events], [20, 23, 18])
        self.assertTrue(events[0]["t"] <= events[1]["t"] <= events[2]["t"])

        # Unknown / touch-style key is rejected
        with self.assertRaises(SystemExit):
            walkctl.main(["press", "--out", str(self.out), "tap"])

    def test_route_tracking_records_step_routes_in_bundle(self):
        dev = _FakeWalkDevice(self.sample_xml, _png_bytes(640, 960))
        with patch.object(walkctl, "_device", return_value=dev):
            walkctl.main([
                "init", "--out", str(self.out), "--app", "Clock",
                "--pkg", "com.crowleysimon.clock.debug", "--sha", "abc1234",
                "--route", "Home", "--delay", "0",
            ])
            walkctl.main([
                "capture", "--out", str(self.out), "home", "--note", "Home screen",
            ])
            walkctl.main([
                "press", "--out", str(self.out), "--route", "Settings", "--delay", "0", "down",
            ])
            walkctl.main([
                "capture", "--out", str(self.out), "settings", "--note", "Settings screen",
            ])
            walkctl.main(["finish", "--out", str(self.out)])

        b = bundle.read_bundle(self.out)
        self.assertEqual(b.routes, ("Home", "Settings"))
        self.assertEqual([s.route for s in b.shots], ["Home", "Settings"])
        self.assertEqual([k.route for k in b.keys], ["Settings"])

    def test_dark_capture_resets_night_mode_even_when_screencap_fails(self):
        dev = _FakeWalkDevice(self.sample_xml, _png_bytes(640, 960))
        with patch.object(walkctl, "_device", return_value=dev), \
                patch("walkctl.time.sleep"):
            walkctl.main([
                "init", "--out", str(self.out), "--app", "Clock",
                "--pkg", "com.crowleysimon.clock.debug", "--sha", "abc1234",
                "--delay", "0",
            ])
            dev.calls.clear()
            orig_screencap = dev.screencap
            calls = {"n": 0}

            def fail_dark_cap(timeout=60):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise DeviceError("screencap died mid-dark")
                return orig_screencap(timeout=timeout)

            dev.screencap = fail_dark_cap
            with self.assertRaises(DeviceError):
                walkctl.main([
                    "capture", "--out", str(self.out), "home", "--dark",
                ])

        self.assertEqual(
            [c for c in dev.calls if c[0] == "set_night_mode"],
            [("set_night_mode", True), ("set_night_mode", False)],
        )

    def _init_walk(self, dev: _FakeWalkDevice) -> None:
        with patch.object(walkctl, "_device", return_value=dev):
            walkctl.main([
                "init", "--out", str(self.out), "--app", "Clock",
                "--pkg", "com.crowleysimon.clock.debug", "--sha", "abc1234",
                "--delay", "0",
            ])
        dev.calls.clear()

    def test_dark_capture_handles_sigterm_resets_night_mode_and_restores_handler(self):
        dev = _FakeWalkDevice(self.sample_xml, _png_bytes(640, 960))
        self._init_walk(dev)

        def prev_handler(_signum, _frame):
            pass

        orig = signal.signal(signal.SIGTERM, prev_handler)
        self.addCleanup(signal.signal, signal.SIGTERM, orig)

        orig_screencap = dev.screencap
        cap_count = {"n": 0}

        def sigterm_on_dark(timeout=60):
            cap_count["n"] += 1
            if cap_count["n"] == 2:
                os.kill(os.getpid(), signal.SIGTERM)
            return orig_screencap(timeout=timeout)

        dev.screencap = sigterm_on_dark
        with patch.object(walkctl, "_device", return_value=dev), \
                patch("walkctl.time.sleep"):
            with self.assertRaises(SystemExit) as cm:
                walkctl.main([
                    "capture", "--out", str(self.out), "home", "--dark",
                ])

        self.assertEqual(cm.exception.code, 128 + signal.SIGTERM)
        self.assertEqual(
            [c for c in dev.calls if c[0] == "set_night_mode"],
            [("set_night_mode", True), ("set_night_mode", False)],
        )
        self.assertIs(signal.getsignal(signal.SIGTERM), prev_handler)

    def test_dark_capture_resets_night_mode_on_keyboard_interrupt_and_off_main_thread(self):
        dev = _FakeWalkDevice(self.sample_xml, _png_bytes(640, 960))
        self._init_walk(dev)
        orig_screencap = dev.screencap
        cap_count = {"n": 0}

        def kbd_on_dark(timeout=60):
            cap_count["n"] += 1
            if cap_count["n"] == 2:
                raise KeyboardInterrupt()
            return orig_screencap(timeout=timeout)

        dev.screencap = kbd_on_dark
        prev_sig = signal.getsignal(signal.SIGTERM)
        with patch.object(walkctl, "_device", return_value=dev), \
                patch("walkctl.time.sleep"):
            with self.assertRaises(KeyboardInterrupt):
                walkctl.main(["capture", "--out", str(self.out), "home", "--dark"])
        self.assertEqual(
            [c for c in dev.calls if c[0] == "set_night_mode"],
            [("set_night_mode", True), ("set_night_mode", False)],
        )
        self.assertEqual(signal.getsignal(signal.SIGTERM), prev_sig)

        # Off main thread: signal handler install is skipped cleanly
        dev2 = _FakeWalkDevice(self.sample_xml, _png_bytes(640, 960))
        dev2.calls.clear()
        errors: list[BaseException] = []

        def worker():
            try:
                walkctl.main(["capture", "--out", str(self.out), "home2", "--dark"])
            except BaseException as exc:  # pragma: no cover - asserted empty
                errors.append(exc)

        with patch.object(walkctl, "_device", return_value=dev2), \
                patch("walkctl.time.sleep"):
            t = threading.Thread(target=worker)
            t.start()
            t.join(timeout=5)
        self.assertFalse(errors, errors)
        self.assertEqual(
            [c for c in dev2.calls if c[0] == "set_night_mode"],
            [("set_night_mode", True), ("set_night_mode", False)],
        )

    def test_dark_capture_night_mode_reset_failure_fails_nonzero_and_warns_when_no_primary_error(self):
        for exc_cls in (DeviceError, Refusal):
            with self.subTest(exc_cls=exc_cls.__name__):
                dev = _FakeWalkDevice(self.sample_xml, _png_bytes(640, 960))
                self._init_walk(dev)
                dev.fail_on["night_False"] = exc_cls("night mode reset broke")

                err_buf = io.StringIO()
                prev_sig = signal.getsignal(signal.SIGTERM)
                with patch.object(walkctl, "_device", return_value=dev), \
                        patch("walkctl.time.sleep"), \
                        contextlib.redirect_stderr(err_buf):
                    with self.assertRaises(SystemExit) as cm:
                        walkctl.main([
                            "capture", "--out", str(self.out), "home", "--dark",
                        ])

                self.assertNotEqual(cm.exception.code, 0)
                self.assertIn("night mode", err_buf.getvalue().lower())
                self.assertIn("night mode reset broke", err_buf.getvalue())
                self.assertEqual(signal.getsignal(signal.SIGTERM), prev_sig)

    def test_dark_capture_night_mode_reset_failure_does_not_mask_primary_error(self):
        for reset_exc_cls in (DeviceError, Refusal):
            with self.subTest(reset_exc_cls=reset_exc_cls.__name__):
                dev = _FakeWalkDevice(self.sample_xml, _png_bytes(640, 960))
                self._init_walk(dev)
                dev.fail_on["night_False"] = reset_exc_cls("night mode reset broke")

                orig_screencap = dev.screencap
                cap_count = {"n": 0}

                def fail_dark_cap(timeout=60):
                    cap_count["n"] += 1
                    if cap_count["n"] == 2:
                        raise DeviceError("screencap died mid-dark")
                    return orig_screencap(timeout=timeout)

                dev.screencap = fail_dark_cap
                err_buf = io.StringIO()
                prev_sig = signal.getsignal(signal.SIGTERM)
                with patch.object(walkctl, "_device", return_value=dev), \
                        patch("walkctl.time.sleep"), \
                        contextlib.redirect_stderr(err_buf):
                    with self.assertRaises(DeviceError) as cm:
                        walkctl.main([
                            "capture", "--out", str(self.out), "home", "--dark",
                        ])

                self.assertEqual(str(cm.exception), "screencap died mid-dark")
                self.assertIn("night mode", err_buf.getvalue().lower())
                self.assertIn("night mode reset broke", err_buf.getvalue())
                self.assertEqual(signal.getsignal(signal.SIGTERM), prev_sig)

    def test_type_command_sends_input_text_and_logs_monotonic_keys(self):
        dev = _FakeWalkDevice(self.sample_xml)
        with patch.object(walkctl, "_device", return_value=dev):
            self.assertEqual(walkctl.main([
                "init", "--out", str(self.out), "--app", "Clock",
                "--pkg", "com.crowleysimon.clock.debug", "--sha", "abc1234",
                "--delay", "0",
            ]), 0)
            self.assertEqual(walkctl.main([
                "press", "--out", str(self.out), "--delay", "0", "down",
            ]), 0)
            self.assertEqual(walkctl.main([
                "type", "--out", str(self.out), "--delay", "0", "hello world",
            ]), 0)

        self.assertIn(("input_text", "hello%sworld"), dev.calls)
        events = [json.loads(ln) for ln in (self.out / "keys.ndjson").read_text().splitlines() if ln.strip()]
        self.assertEqual(len(events), 2)
        self.assertLessEqual(events[0]["t"], events[1]["t"])

    def test_shell_escape_input_text_escapes_metacharacters_and_spaces(self):
        raw = 'a\\b"c\'d$e`f;g&h|i(j)k<l>m*n?o~p!q r'
        expected = r'a\\b\"c\'d\$e\`f\;g\&h\|i\(j\)k\<l\>m\*n\?o\~p\!q%sr'
        self.assertEqual(walkctl._shell_escape_input_text(raw), expected)

    def test_shell_escape_input_text_rejects_control_chars(self):
        for bad in ("hi\nid", "hi\rid", "hi\x00id", "hi\tid", "hi\x1b[31m", "hi\x7fid"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    walkctl._shell_escape_input_text(bad)

    def test_type_command_rejects_control_chars_without_calling_adb(self):
        dev = _FakeWalkDevice(self.sample_xml)
        with patch.object(walkctl, "_device", return_value=dev):
            walkctl.main([
                "init", "--out", str(self.out), "--app", "Clock",
                "--pkg", "com.crowleysimon.clock.debug", "--sha", "abc1234",
                "--delay", "0",
            ])
            for bad in ("hi\nid", "hi\rid", "hi\x00id"):
                with self.subTest(bad=bad):
                    with self.assertRaises(ValueError):
                        walkctl.main([
                            "type", "--out", str(self.out), "--delay", "0", bad,
                        ])

        self.assertFalse(any(c[0] == "input_text" for c in dev.calls))
        self.assertEqual((self.out / "keys.ndjson").read_text(), "")

    def test_type_command_escapes_shell_metacharacters(self):
        dev = _FakeWalkDevice(self.sample_xml)
        with patch.object(walkctl, "_device", return_value=dev):
            walkctl.main([
                "init", "--out", str(self.out), "--app", "Clock",
                "--pkg", "com.crowleysimon.clock.debug", "--sha", "abc1234",
                "--delay", "0",
            ])
            walkctl.main([
                "type", "--out", str(self.out), "--delay", "0", "hi; $(id)",
            ])

        self.assertIn(("input_text", r"hi\;%s\$\(id\)"), dev.calls)

    def test_state_mutating_commands_fail_when_adb_errors(self):
        dev_bad_start = _FakeWalkDevice(self.sample_xml)
        dev_bad_start.fail_on["am_start"] = DeviceError("adb start failed")
        with patch.object(walkctl, "_device", return_value=dev_bad_start):
            with self.assertRaises(DeviceError):
                walkctl.main([
                    "init", "--out", str(self.out), "--app", "Clock",
                    "--pkg", "com.crowleysimon.clock.debug", "--sha", "abc1234",
                    "--delay", "0",
                ])

        dev = _FakeWalkDevice(self.sample_xml)
        with patch.object(walkctl, "_device", return_value=dev):
            walkctl.main([
                "init", "--out", str(self.out), "--app", "Clock",
                "--pkg", "com.crowleysimon.clock.debug", "--sha", "abc1234",
                "--delay", "0",
            ])
            dev.fail_on["keyevent"] = DeviceError("keyevent failed")
            dev.fail_on["input_text"] = DeviceError("text failed")
            with self.assertRaises(DeviceError):
                walkctl.press_keys(self.out, ["down"], delay=0)
            with self.assertRaises(DeviceError):
                walkctl.main([
                    "type", "--out", str(self.out), "--delay", "0", "abc",
                ])
        self.assertEqual((self.out / "keys.ndjson").read_text(), "")


if __name__ == "__main__":
    unittest.main()
