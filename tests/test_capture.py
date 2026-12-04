import json
import tempfile
import unittest
from pathlib import Path

import harness
from bundle import read_bundle
from capture import (
    ANDROID_KEYCODES,
    CaptureError,
    Recorder,
    load_keymap,
    parse_getevent_line,
)


class RecorderTest(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp())

    def test_collects_artifacts_into_a_valid_bundle(self):
        r = Recorder(app="podcasts", device="emulator-5554", source="human", out=self.out / "run-1")
        r.add_shot_bytes("home", harness.PNG_1PX, "Home")
        r.add_shot_bytes("now-playing", harness.PNG_1PX, "NowPlaying")
        r.add_keys([
            '{"t": 0.5, "keyCode": 20, "repeatCount": 0, "route": "Home"}',
            "",
            '{"t": 0.9, "keyCode": 23, "repeatCount": 0, "route": "NowPlaying"}',
        ])
        r.add_logcat("--------- beginning of main\n")
        path = r.finish(build_sha="dc4d95a", started="2026-09-30T10:00:00Z", duration_s=60.0)
        b = read_bundle(path)
        self.assertEqual(b.meta.app, "podcasts")
        self.assertEqual([s.route for s in b.shots], ["Home", "NowPlaying"])
        self.assertEqual(len(b.keys), 2)

    def test_shot_order_is_insertion_order_with_padded_indices(self):
        r = Recorder(app="Clock", device="d", source="human", out=self.out / "run-1")
        for label, route in [("a", "Home"), ("b", "Timers"), ("c", "Alarms")]:
            r.add_shot_bytes(label, harness.PNG_1PX, route)
        path = r.finish(build_sha="x", started="s", duration_s=1.0)
        b = read_bundle(path)
        self.assertEqual([s.index for s in b.shots], [1, 2, 3])
        self.assertEqual([s.name for s in b.shots],
                         ["0001-a.png", "0002-b.png", "0003-c.png"])

    def test_unparseable_key_line_names_the_line(self):
        r = Recorder(app="a", device="d", source="human", out=self.out / "run-1")
        r.add_shot_bytes("home", harness.PNG_1PX, "Home")
        r.add_keys(['{"t": 0.5,', '{"t": 0.6, "keyCode": 20, "repeatCount": 0, "route": "Home"}'])
        with self.assertRaises(CaptureError) as ctx:
            r.finish(build_sha="x", started="s", duration_s=1.0)
        self.assertIn("line 1", str(ctx.exception))

    def test_key_route_not_visited_names_the_route(self):
        r = Recorder(app="a", device="d", source="human", out=self.out / "run-1")
        r.add_shot_bytes("home", harness.PNG_1PX, "Home")
        r.add_keys(['{"t": 0.5, "keyCode": 20, "repeatCount": 0, "route": "Nowhere"}'])
        with self.assertRaises(CaptureError) as ctx:
            r.finish(build_sha="x", started="s", duration_s=1.0)
        self.assertIn("Nowhere", str(ctx.exception))

    def test_finish_is_idempotent_enough_to_be_re_run(self):
        r = Recorder(app="a", device="d", source="human", out=self.out / "run-1")
        r.add_shot_bytes("home", harness.PNG_1PX, "Home")
        first = r.finish(build_sha="x", started="s", duration_s=1.0)
        second = r.finish(build_sha="x", started="s", duration_s=1.0)
        self.assertEqual(first, second)
        self.assertEqual(read_bundle(first).shots, read_bundle(second).shots)


class GeteventParseTest(unittest.TestCase):
    """parse_getevent_line maps nothing. The device half is measured, not guessed."""

    def test_returns_raw_linux_code_and_value(self):
        # Linux KEY_DOWN is 0x6c. value 1 = down.
        self.assertEqual(
            parse_getevent_line("[  123.456789] /dev/input/event2: 0001 006c 00000001"),
            (0x6C, 1),
        )

    def test_value_two_is_a_repeat(self):
        self.assertEqual(
            parse_getevent_line("[  123.500000] /dev/input/event2: 0001 006c 00000002"),
            (0x6C, 2),
        )

    def test_value_zero_is_an_upstroke(self):
        self.assertEqual(
            parse_getevent_line("[  123.600000] /dev/input/event2: 0001 006c 00000000"),
            (0x6C, 0),
        )

    def test_non_key_events_are_ignored(self):
        self.assertIsNone(parse_getevent_line(
            "[  123.000000] /dev/input/event2: 0003 0000 00000123"
        ))

    def test_garbage_is_ignored_not_an_error(self):
        self.assertIsNone(parse_getevent_line("--------- beginning of main"))
        self.assertIsNone(parse_getevent_line(""))
        self.assertIsNone(parse_getevent_line("[  1.0] /dev/input/event2: 0001 00"))


class KeymapTest(unittest.TestCase):
    """The device half comes from measurement; the API half is contract."""

    def test_load_keymap_resolves_measured_codes(self):
        p = Path(tempfile.mkdtemp()) / "keymap.json"
        p.write_text(json.dumps({"DPAD_DOWN": "0x6c", "DPAD_CENTER": "0x1c"}))
        km = load_keymap(p)
        self.assertEqual(km, {0x6C: 20, 0x1C: 23})

    def test_android_keycodes_are_the_documented_constants(self):
        self.assertEqual(ANDROID_KEYCODES["DPAD_UP"], 19)
        self.assertEqual(ANDROID_KEYCODES["DPAD_DOWN"], 20)
        self.assertEqual(ANDROID_KEYCODES["DPAD_CENTER"], 23)
        self.assertEqual(ANDROID_KEYCODES["BACK"], 4)
        self.assertEqual(ANDROID_KEYCODES["KEY_1"], 8)

    def test_unknown_key_name_is_rejected_naming_it(self):
        p = Path(tempfile.mkdtemp()) / "keymap.json"
        p.write_text(json.dumps({"DPAD_DIAG": "0x6c"}))
        with self.assertRaises(CaptureError) as ctx:
            load_keymap(p)
        self.assertIn("DPAD_DIAG", str(ctx.exception))

    def test_unparseable_keymap_raises_naming_the_file(self):
        """Unparseable raises, naming the file -- a bare JSONDecodeError
        would reach the caller with no idea which file went wrong."""
        p = Path(tempfile.mkdtemp()) / "keymap.json"
        p.write_text("{not json")
        with self.assertRaises(CaptureError) as ctx:
            load_keymap(p)
        self.assertIn(str(p), str(ctx.exception))

    def test_unmapped_linux_code_is_skipped_not_guessed(self):
        p = Path(tempfile.mkdtemp()) / "keymap.json"
        p.write_text(json.dumps({"DPAD_DOWN": "0x6c"}))
        km = load_keymap(p)
        r = Recorder(app="a", device="d", source="human",
                     out=Path(tempfile.mkdtemp()) / "run-1")
        r.add_shot_bytes("home", harness.PNG_1PX, "Home")
        # 0x14 is KEY_T. It is not in the measured keymap, so it must not
        # become a key event at all -- certainly not a guessed one.
        added = r.add_getevent(
            ["[ 1.0] /dev/input/event2: 0001 0014 00000001"], km
        )
        self.assertEqual(added, 0)

    def test_key_events_are_attributed_to_the_latest_shot_route(self):
        p = Path(tempfile.mkdtemp()) / "keymap.json"
        p.write_text(json.dumps({"DPAD_DOWN": "0x6c"}))
        km = load_keymap(p)
        out = Path(tempfile.mkdtemp()) / "run-1"
        r = Recorder(app="a", device="d", source="human", out=out)
        r.add_shot_bytes("home", harness.PNG_1PX, "Home")
        r.add_shot_bytes("now", harness.PNG_1PX, "NowPlaying")
        added = r.add_getevent(
            [
                "[ 1.0] /dev/input/event2: 0001 006c 00000001",
                "[ 1.1] /dev/input/event2: 0001 006c 00000000",
            ],
            km,
        )
        self.assertEqual(added, 1)  # downstrokes only
        r.finish(build_sha="x", started="s", duration_s=1.0)
        b = read_bundle(out)
        self.assertEqual(b.keys[0].route, "NowPlaying")
        self.assertEqual(b.keys[0].keyCode, 20)
        self.assertEqual(b.keys[0].repeatCount, 0)
