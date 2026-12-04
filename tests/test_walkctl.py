"""Unit tests for the keypad-only walkctl driver (`walkctl.py`)."""
from __future__ import annotations

import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import checker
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


class WalkctlTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.out = self.tmp / "autoland-Clock-1"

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
        sample_xml = (
            '<hierarchy>'
            '<node text="Clock" package="com.crowleysimon.clock.debug" bounds="[0,0][640,960]" />'
            '</hierarchy>'
        )
        png = _png_bytes(640, 960)
        adb_calls: list[tuple[str, ...]] = []

        class _Proc:
            def __init__(self, stdout: bytes = b"", returncode: int = 0):
                self.stdout = stdout
                self.returncode = returncode

        def fake_adb(adb, serial, *args, timeout=30):
            adb_calls.append(args)
            if args[:2] == ("exec-out", "uiautomator"):
                return _Proc(sample_xml.encode("utf-8"))
            if args[:2] == ("exec-out", "screencap"):
                return _Proc(png)
            if args[:2] == ("logcat", "-d"):
                return _Proc(b"I ActivityManager: Displayed com.crowleysimon.clock.debug\n")
            return _Proc(b"com.crowleysimon.clock.debug/.MainActivity\n")

        with patch.object(walkctl, "_adb_run", side_effect=fake_adb):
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

    def test_type_command_sends_input_text_and_logs_monotonic_keys(self):
        sample_xml = (
            '<hierarchy>'
            '<node text="Clock" package="com.crowleysimon.clock.debug" bounds="[0,0][640,960]" />'
            '</hierarchy>'
        )
        adb_calls: list[tuple[str, ...]] = []

        class _Proc:
            def __init__(self, stdout: bytes = b"", returncode: int = 0):
                self.stdout = stdout
                self.returncode = returncode

        def fake_adb(adb, serial, *args, timeout=30):
            adb_calls.append(args)
            if args[:2] == ("exec-out", "uiautomator"):
                return _Proc(sample_xml.encode("utf-8"))
            return _Proc(b"com.crowleysimon.clock.debug/.MainActivity\n")

        with patch.object(walkctl, "_adb_run", side_effect=fake_adb):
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

        self.assertTrue(
            any(c[:3] == ("shell", "input", "text") and c[3] == "hello%sworld" for c in adb_calls),
            adb_calls,
        )
        events = [json.loads(ln) for ln in (self.out / "keys.ndjson").read_text().splitlines() if ln.strip()]
        self.assertEqual(len(events), 2)
        self.assertLessEqual(events[0]["t"], events[1]["t"])


if __name__ == "__main__":
    unittest.main()
