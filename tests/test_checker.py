import json
import struct
import tempfile
import unittest
from pathlib import Path

import checker


def _png_header(w: int = 640, h: int = 960) -> bytes:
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


def _write_bundle(
    root: Path,
    *,
    app: str = "Clock",
    shots: dict[str, bytes] | None = None,
    xmls: dict[str, str] | None = None,
    logcat: str = "",
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    shots_dir = root / "shots"
    shots_dir.mkdir(exist_ok=True)
    xml_dir = root / "xml"
    xml_dir.mkdir(exist_ok=True)

    if shots is None:
        shots = {"0001-home-light.png": _png_header(640, 960)}
    if xmls is None:
        xmls = {
            "0001-home.xml": (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<hierarchy rotation="0">'
                '<node index="0" text="" resource-id="" class="android.widget.FrameLayout" '
                'package="com.crowleysimon.clock.debug" bounds="[0,0][640,960]">'
                '<node index="0" text="Timers" resource-id="screen-header" '
                'class="android.view.View" package="com.crowleysimon.clock.debug" '
                'bounds="[0,48][640,116]" />'
                '<node index="1" text="00:00" resource-id="" '
                'class="android.widget.TextView" package="com.crowleysimon.clock.debug" '
                'bounds="[24,200][616,320]" />'
                '<node index="2" text="" resource-id="hint-bar" '
                'class="android.view.View" package="com.crowleysimon.clock.debug" '
                'bounds="[0,884][640,960]" />'
                "</node>"
                "</hierarchy>"
            )
        }

    routes_map = {}
    for name, data in shots.items():
        (shots_dir / name).write_bytes(data)
        routes_map[name] = "Probe"
    for name, text in xmls.items():
        (xml_dir / name).write_text(text, encoding="utf-8")

    (shots_dir / "routes.json").write_text(json.dumps({"shots": routes_map}), encoding="utf-8")
    (root / "route-map.json").write_text(json.dumps({"routes": ["Probe"], "Probe": len(xmls)}), encoding="utf-8")
    (root / "keys.ndjson").write_text(
        json.dumps({"t": 1.0, "keyCode": 20, "repeatCount": 0, "route": "Probe"}) + "\n",
        encoding="utf-8",
    )
    (root / "notes.json").write_text(
        json.dumps({name: "checked home screen" for name in shots}),
        encoding="utf-8",
    )
    (root / "meta.json").write_text(
        json.dumps({
            "app": app,
            "build_sha": "abc1234",
            "device": "emulator-5554",
            "source": "probe",
            "modes": ["light"],
            "started": "2026-11-26T08:00:00Z",
            "duration_s": 12.5,
            "schema": 1,
        }),
        encoding="utf-8",
    )
    (root / "logcat.txt").write_text(logcat, encoding="utf-8")
    return root


class CheckerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.debug_pkg = "com.crowleysimon.clock.debug"
        self.release_pkg = "com.crowleysimon.clock"
        self.ok_sanity = [
            ("geometry", True, "640x960 @ 320 dpi"),
            ("ime-is-tt9", True, "io.github.sspanak.tt9/.ime.TraditionalT9"),
        ]

    def test_clean_bundle_passes_all_rules(self):
        b = _write_bundle(self.tmp / "b1")
        rep = checker.check_bundle(b, self.debug_pkg, self.release_pkg, self.ok_sanity)
        self.assertTrue(rep.passed, rep.findings)
        self.assertEqual(rep.findings, ())
        self.assertEqual(rep.screens_checked, 1)

    def test_strips_trailing_uiautomator_tty_status_line_and_rejects_truncated_xml(self):
        good_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<hierarchy rotation="0">'
            '<node text="Hi" resource-id="" class="android.widget.TextView" '
            f'package="{self.debug_pkg}" bounds="[0,0][640,960]" />'
            "</hierarchy>UI hierchary dumped to: /dev/tty\n"
        )
        b1 = _write_bundle(self.tmp / "tty", xmls={"0001-home.xml": good_xml})
        self.assertTrue(checker.check_bundle(b1, self.debug_pkg, self.release_pkg, self.ok_sanity).passed)

        b2 = _write_bundle(self.tmp / "trunc", xmls={"0001-home.xml": "<hierarchy><node"})
        rep2 = checker.check_bundle(b2, self.debug_pkg, self.release_pkg, self.ok_sanity)
        self.assertFalse(rep2.passed)
        self.assertTrue(any(f.rule_id == "xml-app-present" for f in rep2.findings))

    def test_fails_when_post_walk_sanity_fails(self):
        b = _write_bundle(self.tmp / "san")
        bad_sanity = [("ime-is-tt9", False, "default IME is gboard")]
        rep = checker.check_bundle(b, self.debug_pkg, self.release_pkg, bad_sanity)
        self.assertFalse(rep.passed)
        self.assertTrue(any(f.rule_id == "post-emu-sanity" for f in rep.findings))

    def test_fails_on_wrong_png_dimensions_or_corrupt_png(self):
        b = _write_bundle(self.tmp / "dim", shots={"0001-home-light.png": _png_header(320, 480)})
        rep = checker.check_bundle(b, self.debug_pkg, self.release_pkg, self.ok_sanity)
        self.assertFalse(rep.passed)
        self.assertTrue(any(f.rule_id == "bundle-valid" for f in rep.findings))

    def test_permission_dialog_on_first_shot_fails_by_default_and_passes_with_flag_when_later_shot_reaches_app(self):
        perm_xml = (
            '<hierarchy><node text="Allow" resource-id="" class="android.widget.Button" '
            'package="com.google.android.permissioncontroller" bounds="[40,400][600,480]" /></hierarchy>'
        )
        app_xml = (
            f'<hierarchy><node text="Home" resource-id="" class="android.widget.TextView" '
            f'package="{self.debug_pkg}" bounds="[0,0][640,960]" /></hierarchy>'
        )
        b = _write_bundle(
            self.tmp / "perm",
            shots={
                "0001-perm-light.png": _png_header(),
                "0002-home-light.png": _png_header(),
            },
            xmls={"0001-perm.xml": perm_xml, "0002-home.xml": app_xml},
        )
        rep_strict = checker.check_bundle(b, self.debug_pkg, self.release_pkg, self.ok_sanity)
        self.assertFalse(rep_strict.passed)
        self.assertTrue(any(f.rule_id == "xml-app-present" for f in rep_strict.findings))

        rep_allowed = checker.check_bundle(
            b, self.debug_pkg, self.release_pkg, self.ok_sanity, allow_permission_dialog_first=True
        )
        self.assertTrue(rep_allowed.passed, rep_allowed.findings)

        # Even with allow_permission_dialog_first=True, zero app screens across the walk must fail
        b_none = _write_bundle(
            self.tmp / "perm_only",
            shots={"0001-perm-light.png": _png_header()},
            xmls={"0001-perm.xml": perm_xml},
        )
        rep_none = checker.check_bundle(
            b_none, self.debug_pkg, self.release_pkg, self.ok_sanity, allow_permission_dialog_first=True
        )
        self.assertFalse(rep_none.passed)

    def test_detects_app_crash_or_anr_and_ignores_other_packages(self):
        other_crash = (
            "E AndroidRuntime: FATAL EXCEPTION: main\n"
            "E AndroidRuntime: Process: com.example.other, PID: 9999\n"
        )
        b_ok = _write_bundle(self.tmp / "log_ok", logcat=other_crash)
        self.assertTrue(checker.check_bundle(b_ok, self.debug_pkg, self.release_pkg, self.ok_sanity).passed)

        own_crash = (
            "E AndroidRuntime: FATAL EXCEPTION: main\n"
            "I WindowManager: WIN DEATH: Window{1234 u0 com.crowleysimon.clock}\n"
            f"E AndroidRuntime: Process: {self.debug_pkg}, PID: 1234\n"
        )
        b_bad = _write_bundle(self.tmp / "log_bad", logcat=own_crash)
        rep = checker.check_bundle(b_bad, self.debug_pkg, self.release_pkg, self.ok_sanity)
        self.assertFalse(rep.passed)
        self.assertTrue(any(f.rule_id == "no-crash-or-anr" for f in rep.findings))

        own_anr = f"E ActivityManager: ANR in {self.debug_pkg} (com.crowleysimon.clock/.MainActivity)\n"
        b_anr = _write_bundle(self.tmp / "log_anr", logcat=own_anr)
        rep_anr = checker.check_bundle(b_anr, self.debug_pkg, self.release_pkg, self.ok_sanity)
        self.assertFalse(rep_anr.passed)
        self.assertTrue(any(f.rule_id == "no-crash-or-anr" for f in rep_anr.findings))

    def test_fails_on_out_of_screen_or_zero_size_text_bounds(self):
        bad_xml = (
            f'<hierarchy><node text="" package="{self.debug_pkg}" bounds="[0,0][640,960]">'
            f'<node text="Clipped" package="{self.debug_pkg}" bounds="[10,100][680,140]" />'
            f'<node text="Collapsed" package="{self.debug_pkg}" bounds="[10,200][100,200]" />'
            "</node></hierarchy>"
        )
        b = _write_bundle(self.tmp / "bounds", xmls={"0001-home.xml": bad_xml})
        rep = checker.check_bundle(b, self.debug_pkg, self.release_pkg, self.ok_sanity)
        self.assertFalse(rep.passed)
        self.assertEqual(sum(1 for f in rep.findings if f.rule_id == "bounds-within-screen"), 2)

    def test_hint_bar_and_screen_header_geometry_rules_and_tt9_ime_exemption(self):
        floating_xml = (
            f'<hierarchy><node text="" package="{self.debug_pkg}" bounds="[0,0][640,960]">'
            f'<node text="TallHeader" resource-id="id/screen-header" package="{self.debug_pkg}" bounds="[0,48][640,260]" />'
            f'<node text="" resource-id="hint-bar" package="{self.debug_pkg}" bounds="[0,600][640,680]" />'
            "</node></hierarchy>"
        )
        b_float = _write_bundle(self.tmp / "float", xmls={"0001-home.xml": floating_xml})
        rep = checker.check_bundle(b_float, self.debug_pkg, self.release_pkg, self.ok_sanity)
        self.assertFalse(rep.passed)
        rules = {f.rule_id for f in rep.findings}
        self.assertIn("hint-bar-geometry", rules)
        self.assertIn("screen-header-geometry", rules)

        # When TT9 IME window is visible, hint-bar lifted above IME does not fail hint-bar-geometry
        ime_xml = (
            "<hierarchy>"
            f'<node text="" package="{self.debug_pkg}" bounds="[0,0][640,960]">'
            f'<node text="" resource-id="hint-bar" package="{self.debug_pkg}" bounds="[0,600][640,680]" />'
            "</node>"
            '<node text="abc" package="io.github.sspanak.tt9" bounds="[0,680][640,960]" />'
            "</hierarchy>"
        )
        b_ime = _write_bundle(self.tmp / "ime", xmls={"0001-home.xml": ime_xml})
        rep_ime = checker.check_bundle(b_ime, self.debug_pkg, self.release_pkg, self.ok_sanity)
        self.assertTrue(rep_ime.passed, rep_ime.findings)

    def test_accepts_dark_and_light_suffixed_xml_dumps(self):
        xml_body = (
            f'<hierarchy><node text="Settings" package="{self.debug_pkg}" bounds="[0,0][640,960]" /></hierarchy>'
            "UI hierchary dumped to: /dev/tty\n"
        )
        b = _write_bundle(
            self.tmp / "dark_xml",
            shots={"0001-panel-dark.png": _png_header(640, 960)},
            xmls={"0001-panel-dark.xml": xml_body},
        )
        rep = checker.check_bundle(b, self.debug_pkg, self.release_pkg, self.ok_sanity)
        self.assertTrue(rep.passed, rep.findings)
        self.assertEqual(rep.screens_checked, 1)


if __name__ == "__main__":
    unittest.main()
