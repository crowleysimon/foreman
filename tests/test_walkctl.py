"""Unit tests for the keypad-only walkctl driver (`walkctl.py`)."""
from __future__ import annotations

import json
import struct
import subprocess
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
            def __init__(self, stdout: bytes = b"", returncode: int = 0, stderr: bytes = b""):
                self.stdout = stdout
                self.returncode = returncode
                self.stderr = stderr

        def fake_adb(adb, serial, *args, timeout=30, check=False):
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
            def __init__(self, stdout: bytes = b"", returncode: int = 0, stderr: bytes = b""):
                self.stdout = stdout
                self.returncode = returncode
                self.stderr = stderr

        def fake_adb(adb, serial, *args, timeout=30, check=False):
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
        sample_xml = (
            '<hierarchy>'
            '<node text="Clock" package="com.crowleysimon.clock.debug" bounds="[0,0][640,960]" />'
            '</hierarchy>'
        )
        input_calls: list[tuple[str, ...]] = []

        class _Proc:
            def __init__(self, stdout: bytes = b"", returncode: int = 0, stderr: bytes = b""):
                self.stdout = stdout
                self.returncode = returncode
                self.stderr = stderr

        def fake_adb(adb, serial, *args, timeout=30, check=False):
            if args[:3] == ("shell", "input", "text"):
                input_calls.append(args)
            if args[:2] == ("exec-out", "uiautomator"):
                return _Proc(sample_xml.encode("utf-8"))
            return _Proc(b"com.crowleysimon.clock.debug/.MainActivity\n")

        with patch.object(walkctl, "_adb_run", side_effect=fake_adb):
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

        self.assertEqual(input_calls, [])
        self.assertEqual((self.out / "keys.ndjson").read_text(), "")

    def test_type_command_escapes_shell_metacharacters(self):
        sample_xml = (
            '<hierarchy>'
            '<node text="Clock" package="com.crowleysimon.clock.debug" bounds="[0,0][640,960]" />'
            '</hierarchy>'
        )
        adb_calls: list[tuple[tuple[str, ...], bool]] = []

        class _Proc:
            def __init__(self, stdout: bytes = b"", returncode: int = 0, stderr: bytes = b""):
                self.stdout = stdout
                self.returncode = returncode
                self.stderr = stderr

        def fake_adb(adb, serial, *args, timeout=30, check=False):
            adb_calls.append((args, check))
            if args[:2] == ("exec-out", "uiautomator"):
                return _Proc(sample_xml.encode("utf-8"))
            return _Proc(b"com.crowleysimon.clock.debug/.MainActivity\n")

        with patch.object(walkctl, "_adb_run", side_effect=fake_adb):
            walkctl.main([
                "init", "--out", str(self.out), "--app", "Clock",
                "--pkg", "com.crowleysimon.clock.debug", "--sha", "abc1234",
                "--delay", "0",
            ])
            walkctl.main([
                "type", "--out", str(self.out), "--delay", "0", "hi; $(id)",
            ])

        self.assertTrue(
            any(
                args[:3] == ("shell", "input", "text")
                and args[3] == r"hi\;%s\$\(id\)"
                and check is True
                for args, check in adb_calls
            ),
            adb_calls,
        )

    def test_adb_run_check_raises_on_nonzero_returncode(self):
        fail_proc = subprocess.CompletedProcess(
            ["adb", "-s", "EM1", "shell", "input", "keyevent", "20"],
            returncode=1,
            stdout=b"",
            stderr=b"device offline",
        )
        with patch.object(walkctl.subprocess, "run", return_value=fail_proc):
            res = walkctl._adb_run("adb", "EM1", "shell", "input", "keyevent", "20")
            self.assertEqual(res.returncode, 1)
            with self.assertRaises(RuntimeError) as ctx:
                walkctl._adb_run("adb", "EM1", "shell", "input", "keyevent", "20", check=True)
            self.assertIn("device offline", str(ctx.exception))

    def test_state_mutating_commands_fail_when_adb_errors(self):
        class _Proc:
            def __init__(self, stdout: bytes = b"", returncode: int = 0, stderr: bytes = b""):
                self.stdout = stdout
                self.returncode = returncode
                self.stderr = stderr

        sample_xml = (
            '<hierarchy>'
            '<node text="Clock" package="com.crowleysimon.clock.debug" bounds="[0,0][640,960]" />'
            '</hierarchy>'
        )

        def fail_start(adb, serial, *args, timeout=30, check=False):
            if args[:3] == ("shell", "am", "start"):
                proc = _Proc(b"", returncode=1, stderr=b"start failed")
                if check:
                    raise RuntimeError("adb start failed")
                return proc
            if args[:2] == ("exec-out", "uiautomator"):
                return _Proc(sample_xml.encode("utf-8"))
            return _Proc(b"com.crowleysimon.clock.debug/.MainActivity\n")

        with patch.object(walkctl, "_adb_run", side_effect=fail_start):
            with self.assertRaises(RuntimeError):
                walkctl.main([
                    "init", "--out", str(self.out), "--app", "Clock",
                    "--pkg", "com.crowleysimon.clock.debug", "--sha", "abc1234",
                    "--delay", "0",
                ])

        def ok_init_then_fail_input(adb, serial, *args, timeout=30, check=False):
            if args[:3] == ("shell", "input", "keyevent"):
                self.assertTrue(check, "press_keys must pass check=True")
                raise RuntimeError("keyevent failed")
            if args[:3] == ("shell", "input", "text"):
                self.assertTrue(check, "cmd_type must pass check=True")
                raise RuntimeError("text failed")
            if args[:2] == ("exec-out", "uiautomator"):
                return _Proc(sample_xml.encode("utf-8"))
            return _Proc(b"com.crowleysimon.clock.debug/.MainActivity\n")

        with patch.object(walkctl, "_adb_run", side_effect=ok_init_then_fail_input):
            walkctl.main([
                "init", "--out", str(self.out), "--app", "Clock",
                "--pkg", "com.crowleysimon.clock.debug", "--sha", "abc1234",
                "--delay", "0",
            ])
            with self.assertRaises(RuntimeError):
                walkctl.press_keys(self.out, ["down"], delay=0)
            with self.assertRaises(RuntimeError):
                walkctl.main([
                    "type", "--out", str(self.out), "--delay", "0", "abc",
                ])
        self.assertEqual((self.out / "keys.ndjson").read_text(), "")


if __name__ == "__main__":
    unittest.main()
