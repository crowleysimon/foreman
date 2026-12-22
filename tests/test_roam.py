"""The roamer's gap report, and the composition that writes a run bundle.

The report is a measurement of what the walk did: screens reached (by the
app's view hierarchy), key pairs pressed, key pairs it could not press and
why, and how many routes the app's nav declares. Which declared route each screen corresponds
to is NOT measured -- pixels and on-screen text cannot say -- and the report
says so instead of name-matching its way to a coverage number. An absence of
measurement is never converted into a claim; the earlier instrument claimed
route coverage it never measured, and that is the defect these tests hold
shut.
"""
import json
import stat
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest import mock

import appstate
from bundle import read_bundle
from capture import CaptureError
from device import Device, DeviceError, Refusal
from explore import KEYS, Screen, Untried, Walk
from foreman import main
from roam import (coverage_gap, declared_routes, report, roam,
                  unresolved_routes)


def walk_of(labels, untried=(), truncated=False, reason="", unmeasured=()):
    screens = tuple(Screen(label=l, png=f"png-{l}".encode(), text=l,
                           key=f"key-{l}") for l in labels)
    return Walk(steps=(), states=screens,
                distinct=tuple(sorted(s.label for s in screens)),
                truncated=truncated, reason=reason, untried=untried,
                unmeasured=tuple(unmeasured))


def blind_screen(label: str) -> Screen:
    """A capture with no app nodes: kept as evidence, marked unmeasured."""
    return Screen(label=label, png=f"png-{label}".encode(), text=label, key="")


class GapTest(unittest.TestCase):
    def test_the_report_does_not_claim_a_route_it_cannot_know(self):
        """The Clock walk's evidence, as measured: screens labelled
        `clock-timers-alarms` and `clock-settings`, and declared routes
        `Home`, `TimerEntry`, `Settings`. Joining those names is coincidence,
        not measurement -- `Settings` matched `settings` in the live run and
        nothing else did -- so the report must not name any route as
        unreached. Review Focus 1's "the gap must be reported, never implied
        away" is served by reporting that the gap is *not measurable yet*
        (it needs the in-app capture hook naming the nav route), never by a
        confident UNREACHED the instrument did not measure.
        """
        g = coverage_gap(["Home", "TimerEntry", "Settings"],
                         walk_of(["clock-timers-alarms", "clock-settings"]))
        text = report(g)
        self.assertNotIn("UNREACHED", text)
        self.assertIn("NOT MEASURED", text)
        self.assertIn("no route is claimed reached or unreached", text)

    def test_the_report_counts_what_it_measures(self):
        """The measured column: distinct screens by app view hierarchy,
        key pairs pressed, key pairs not pressed, and how many routes the
        app declares.
        """
        g = coverage_gap(["Home", "TimerEntry"],
                         walk_of(["clock-timers-alarms", "clock-settings"]))
        self.assertEqual(g.screens, 2)
        self.assertEqual(g.reached, ("clock-settings", "clock-timers-alarms"))
        self.assertEqual(len(g.declared), 2)
        self.assertEqual(g.pressed, 0)
        self.assertEqual(g.unpressed, 2 * len(KEYS))

    def test_the_screen_count_is_by_view_hierarchy_not_by_label(self):
        """Two distinct screens may share a label -- identical text, different
        app view hierarchy (a focused row reads out like an unfocused one).
        The count is the measurement: the identity key. Labels are display
        names only, and the report's label line counts labels as what they
        are -- the live run claimed "6 distinct label(s)" over one label
        repeated three times. The pixels are deliberately identical here:
        two frames of one screen differing in pixels are ONE screen (the
        Clock walk's render jitter), never two.
        """
        twins = (Screen(label="clock-timers-alarms", png=b"png-1", text="",
                        key="hier-1"),
                 Screen(label="clock-timers-alarms", png=b"png-1", text="",
                        key="hier-2"))
        w = Walk(steps=(), states=twins,
                 distinct=("clock-timers-alarms", "clock-timers-alarms"),
                 truncated=False, reason="", untried=())
        g = coverage_gap(["Home"], w)
        self.assertEqual(g.screens, 2)
        self.assertEqual(g.reached, ("clock-timers-alarms",
                                     "clock-timers-alarms"))
        text = report(g)
        self.assertIn("2 distinct screen(s) by app view hierarchy", text)
        self.assertIn("1 distinct label(s): clock-timers-alarms", text)

    def test_an_untried_pair_is_not_pressed_and_carries_its_reason(self):
        """Task 3's ruling: a pair the walk could not press is not measured.
        It is counted among the pairs not pressed, and its reason is named --
        never folded into a route gap as "no such screen".
        """
        u = Untried(state="h1", label="clock-timers-alarms", key="DOWN",
                    landed=Screen(label="other", png=b"png-other", text="",
                                  key="h9"),
                    reason="relaunch and replay did not reproduce the screen")
        g = coverage_gap(["Home"], walk_of(["clock-timers-alarms"], untried=(u,)))
        self.assertEqual(g.reached, ("clock-timers-alarms",))
        self.assertEqual(g.pressed, 0)
        # This fixture pressed nothing: all 9 pairs stand unpressed, one of
        # them with a recorded refusal.
        self.assertEqual(g.unpressed, 9)
        joined = " ".join(g.notes)
        self.assertIn("not measured", joined)
        self.assertIn("clock-timers-alarms DOWN", joined)

    def test_a_truncated_walk_is_labelled(self):
        w = walk_of(["Home"], truncated=True, reason="step bound 2 reached")
        g = coverage_gap(["Home", "Settings"], w)
        self.assertIn("walk truncated: step bound 2 reached", g.notes)

    def test_the_notes_say_route_coverage_is_not_measured(self):
        """The disclaimer is the report's most important line. It must name
        the missing measurement and the deferred hook in words no reader can
        mistake for a measurement."""
        g = coverage_gap(["Home"], walk_of(["home"]))
        joined = " ".join(g.notes)
        self.assertIn("route coverage NOT MEASURED", joined)
        self.assertIn("Activity.dispatchKeyEvent", joined)
        self.assertIn("later build step", joined)
        self.assertIn("never claimed reached or unreached", joined)

    def test_the_unit_names_unresolved_branches_on_its_own(self):
        """The unit must be self-sufficient: the advertised composition
        coverage_gap(declared_routes(root), walk,
        unresolved=unresolved_routes(root)) must carry the unresolved story
        in its own notes, or a future caller inherits "absent is silent" --
        the exact failure this project exists to prevent.
        """
        g = coverage_gap(["Home"], walk_of(["Home"]), unresolved=["Maybe"])
        joined = " ".join(g.notes)
        self.assertIn("1 nav branch(es) left unresolved", joined)
        self.assertIn("Maybe", joined)
        self.assertIn("not claimed as coverage or as a gap", joined)
        self.assertNotIn("Maybe", g.declared + g.reached)

    def test_an_unreported_unresolved_count_is_stated_not_omitted(self):
        g = coverage_gap(["Home"], walk_of(["Home"]))
        self.assertIn("0 nav branch(es) left unresolved", " ".join(g.notes))

    def test_a_capture_with_no_app_nodes_is_reported_unmeasured(self):
        """The Critical's report shape: zero app nodes is not a screen. The
        capture is counted as unmeasured -- named, with its screenshot kept
        as evidence -- and never counted among the distinct screens. Before
        the fix such a capture shared one constant identity and the report
        said "measured: 1 distinct screen(s)" over an app it never saw."""
        w = walk_of(["clock-timers-alarms"],
                    unmeasured=(blind_screen("send-bug-report"),))
        g = coverage_gap(["Home"], w)
        self.assertEqual(g.screens, 1)
        self.assertIn("1 capture(s) showed no app nodes: screen identity "
                      "unmeasured", g.notes)
        self.assertIn("capture(s) showed no app nodes", report(g))

    def test_key_attribution_is_labelled_approximate(self):
        """The two producers of keys.ndjson disagree about what `route`
        means -- the roamer writes the screen reached after the press, a
        getevent capture writes the most recent screenshot for every key --
        so the attribution is approximate and the report must say so. The
        semantic each producer carries is recorded in bundle's contract
        docstring; a reader must not compare the two as if they matched."""
        g = coverage_gap(["Home"], walk_of(["home"]))
        joined = " ".join(g.notes)
        self.assertIn("key attribution is approximate", joined)
        self.assertIn("the screen reached after the press", joined)

    def test_an_absent_nav_reader_is_unmeasured_not_a_measured_zero(self):
        """route_to_composable returns ({}, ()) both when the app declares no
        routes and when the source glob matched nothing -- a mistyped
        --app-root passes roam's is_dir() check and used to yield a
        confident "measured: 0 declared route(s)". Absent is stated, never
        converted into a claim."""
        g = coverage_gap([], walk_of(["home"]), app_root="/no/such/app")
        text = report(g)
        self.assertNotIn("measured: 0 declared route(s)", text)
        self.assertIn("declared routes unmeasured", text)
        self.assertIn("no nav `when` resolved under /no/such/app",
                      " ".join(g.notes))

    def test_a_measured_zero_declared_still_reads_as_measured(self):
        """The two zeros must not read alike: the nav reader saw a `when`
        (one branch it refused to resolve), so zero declared IS the
        measurement here."""
        g = coverage_gap([], walk_of(["home"]), unresolved=["Maybe"])
        self.assertIn("measured: 0 declared route(s)", report(g))


NAV = """\
@Composable fun HomeScreen() {}
@Composable fun NowPlayingScreen() {}
@Composable fun SettingsScreen() {}
@Composable fun A() {}
@Composable fun B() {}
fun nav() = when (r) {
  Screen.Home -> HomeScreen()
  Screen.NowPlaying -> NowPlayingScreen()
  Screen.Settings -> SettingsScreen()
  Screen.Maybe -> if (dark) A() else B()
}
"""


def app_root_with(text: str) -> Path:
    """An app root whose Kotlin sits where sweep's nav reader looks for it:
    app/src/main/java/**. A file at the root matches no source glob and the
    reader would report no routes at all.
    """
    root = Path(tempfile.mkdtemp())
    src = root / "app" / "src" / "main" / "java"
    src.mkdir(parents=True)
    (src / "App.kt").write_text(text)
    return root


class DeclaredRoutesTest(unittest.TestCase):
    def test_routes_come_from_the_nav_when(self):
        root = app_root_with(
            "@Composable fun HomeScreen() {}\n"
            "@Composable fun SettingsScreen() {}\n"
            "fun nav() = when (r) {\n"
            "  Screen.Home -> HomeScreen()\n"
            "  Screen.Settings -> SettingsScreen()\n"
            "}\n"
        )
        routes = declared_routes(root)
        self.assertEqual(sorted(routes), ["Home", "Settings"])

    def test_an_unresolved_branch_is_not_claimed(self):
        """The design's discipline: no guessing at conditional branches."""
        root = app_root_with(
            "@Composable fun HomeScreen() {}\n"
            "@Composable fun A() {}\n"
            "@Composable fun B() {}\n"
            "fun nav() = when (r) {\n"
            "  Screen.Home -> HomeScreen()\n"
            "  Screen.Maybe -> if (dark) A() else B()\n"
            "}\n"
        )
        routes = declared_routes(root)
        self.assertEqual(routes, ("Home",))

    def test_the_public_path_reaches_the_unresolved_truth(self):
        """The advertised composition must reach the truth without calling a
        private function: declared_routes discards the unresolved branches,
        so coverage_gap(declared_routes(root), walk) always reported "0 left
        unresolved" even when the app had some -- honest about what it
        reported, wrong about the app.
        """
        root = app_root_with(NAV)
        g = coverage_gap(declared_routes(root), walk_of(["Home"]),
                         unresolved=unresolved_routes(root))
        joined = " ".join(g.notes)
        self.assertIn("1 nav branch(es) left unresolved", joined)
        self.assertIn("Maybe", joined)


PKG = "com.crowleysimon.clock"

# A fake adb for a two-screen app: DOWN opens the list, everything else stays
# put. State persists across calls in a file so relaunch-and-replay behaves
# like a device. The screens' uiautomator text is deliberately Clock-shaped:
# the title "Clock" on both, body tokens differing -- two name spaces that
# must not be joined (the declared routes below are the app's nav names).
# __STATE__/__INSTALLED__/__DEVICE__ are filled in by
# fake_adb(); placeholders instead of str.format because the script is full
# of braces.
FAKE_ADB = '''#!/usr/bin/env python3
import sys
from pathlib import Path

STATE = Path("__STATE__")
INSTALLED_LINE = __INSTALLED__
HAS_DEVICE = __DEVICE__

def get():
    return STATE.read_text().strip() if STATE.exists() else "home"

def put(s):
    STATE.write_text(s)

GRAPH = {"home": {"20": "list"}, "list": {}}
TEXTS = {
    "home": ("<node text='Clock' package='com.crowleysimon.clock' />"
             "<node text='Timers' package='com.crowleysimon.clock' />"
             "<node text='Alarms' package='com.crowleysimon.clock' />"),
    "list": ("<node text='Clock' package='com.crowleysimon.clock' />"
             "<node text='Settings' package='com.crowleysimon.clock' />"),
}

args = sys.argv[1:]
if args[:2] == ["-s", "EM1"]:
    args = args[2:]
if args[:1] == ["get-state"]:
    if not HAS_DEVICE:
        sys.exit(1)
    print("device")
elif args[:2] == ["shell", "pm"]:
    sys.stdout.write(INSTALLED_LINE)
elif args[:1] == ["exec-out"]:
    sys.stdout.buffer.write(b"PNG-" + get().encode())
elif args[:2] == ["shell", "uiautomator"]:
    print("UI hierarchy dumped to: /sdcard/ui.xml")
elif args[:2] == ["shell", "rm"]:
    pass
elif args[:2] == ["shell", "cat"]:
    print(TEXTS[get()])
elif args[:2] == ["shell", "input"]:
    put(GRAPH[get()].get(args[3], get()))
elif args[:2] == ["shell", "am"]:
    if "force-stop" in args:
        put("home")
elif args[:2] == ["shell", "dumpsys"]:
    print("  topResumedActivity=ActivityRecord{abc u0 __FOREGROUND__ t1}")
elif args[:1] == ["logcat"]:
    print("--------- beginning of main")
else:
    sys.exit(3)
'''


def fake_adb(root: Path, installed: bool = True, device: bool = True,
             name: str = "adb", foreground: str | None = None) -> Path:
    script = FAKE_ADB.replace("__STATE__", str(root / "screen-state"))
    script = script.replace(
        "__INSTALLED__", repr(f"package:{PKG}\n" if installed else ""))
    script = script.replace("__DEVICE__", repr(device))
    script = script.replace(
        "__FOREGROUND__",
        foreground if foreground is not None else f"{PKG}/.MainActivity")
    adb = root / name
    adb.write_text(script)
    adb.chmod(adb.stat().st_mode | stat.S_IEXEC)
    return adb


class RoamFixture:
    """The shared ground of the composition tests: a temp runs dir, an app
    root with a nav `when`, a keymap and a fake adb."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        patch = mock.patch.object(appstate, "RUNS_DIR", self.tmp / "runs")
        patch.start()
        self.addCleanup(patch.stop)
        self.out = self.tmp / "runs" / "run-1"
        self.keymap = self.tmp / "keymap.json"
        self.keymap.write_text(json.dumps({"DPAD_DOWN": "0x6c"}))
        self.app_root = app_root_with(NAV)

    def run_roam(self, **over):
        args = dict(app="Clock", app_root=self.app_root, pkg=PKG,
                    activity="MainActivity", out=self.out,
                    adb=fake_adb(self.tmp), serial="EM1",
                    keymap_path=self.keymap)
        args.update(over)
        return roam(**args)

    def assert_wrote_nothing(self, out: Path | None = None):
        # Pointed at the run's own out path: a refusal must leave that path
        # (and its parent) uncreated, wherever the caller asked for it.
        out = self.out if out is None else out
        self.assertFalse(out.exists())
        self.assertFalse(out.parent.exists())


class RoamRefusalTest(RoamFixture, unittest.TestCase):
    """Constraint 11 -- refuse, don't warn. Every precondition is a refusal
    before anything is written. The measured keymap is not a precondition for
    this walk (see test_an_absent_keymap_is_stated_not_refused): `explore`
    sends Android keycodes via `input keyevent` and reads no scancodes, so
    there is no guessed-code surface for the keymap to guard.
    """

    def test_an_absent_keymap_is_stated_not_refused(self):
        """Constraint 11's "no measured keymap -- refusal" is scoped to a walk
        that reads key events from getevent: its rationale is never guess
        scancodes. This walk drives with Android keycodes via `input keyevent`
        and reads no scancodes at all, so refusing it for a missing keymap is
        refusing for a thing that is not there. The gap report must say the
        measurement was absent rather than stay silent -- and the
        unmapped-presses note, which is about the measured key surface, only
        appears when a keymap was actually consulted.
        """
        keys = mock.patch("explore.KEYS", (("DOWN", 20), ("UP", 19)))
        keys.start()
        self.addCleanup(keys.stop)
        with mock.patch("time.sleep"):
            path, gap = self.run_roam(keymap_path=None)
        self.assertTrue(path.exists())
        joined = " ".join(gap.notes)
        self.assertIn("no keymap measured; this walk sends Android keycodes "
                      "and does not read scancodes", joined)
        self.assertNotIn("press(es) on keys", joined)

    def test_roam_refuses_when_the_keymap_file_is_missing(self):
        with self.assertRaises(Refusal):
            self.run_roam(keymap_path=self.tmp / "nope.json")
        self.assert_wrote_nothing()

    def test_roam_refuses_when_the_keymap_is_unparseable(self):
        self.keymap.write_text("{not json")
        with self.assertRaises(CaptureError) as cm:
            self.run_roam()
        self.assertIn(str(self.keymap), str(cm.exception))
        self.assert_wrote_nothing()

    def test_roam_refuses_when_the_app_root_is_missing(self):
        with self.assertRaises(Refusal):
            self.run_roam(app_root=self.tmp / "no-such-app")
        self.assert_wrote_nothing()

    def test_roam_refuses_without_a_device(self):
        with self.assertRaises(Refusal):
            self.run_roam(adb=fake_adb(self.tmp, device=False, name="adb-no-device"))
        self.assert_wrote_nothing()

    def test_roam_refuses_when_the_app_is_not_installed(self):
        with self.assertRaises(Refusal):
            self.run_roam(adb=fake_adb(self.tmp, installed=False, name="adb-no-app"))
        self.assert_wrote_nothing()

    def test_roam_refuses_to_write_outside_the_runs_directory(self):
        out = self.tmp / "elsewhere" / "run-1"
        with self.assertRaises(Refusal):
            self.run_roam(out=out)
        self.assert_wrote_nothing(out)

    def test_roam_refuses_when_the_app_does_not_come_to_the_foreground(self):
        """`am start` exited 0 and started nothing (the bare-class component
        bug): the walk would have captured whatever was already on screen --
        18 launcher screenshots and a gap report about the wrong app. The
        Refusal must reach the caller, and no bundle may be written.
        """
        adb = fake_adb(self.tmp, foreground="com.android.launcher3/.Launcher",
                       name="adb-foreign-fg")
        with self.assertRaises(Refusal) as cm:
            self.run_roam(adb=adb)
        msg = str(cm.exception)
        self.assertIn(f"{PKG}/.MainActivity", msg)
        self.assertIn("com.android.launcher3/.Launcher", msg)
        self.assert_wrote_nothing()


class RoamBlindCaptureTest(RoamFixture, unittest.TestCase):
    """The Critical's walk shape, through the composition: a capture with no
    app nodes is unmeasured evidence -- counted in the report, its screenshot
    kept in the bundle, never counted as a screen."""

    def test_a_capture_with_no_app_nodes_is_kept_and_reported_unmeasured(self):
        home = (f"<node text='Clock' package='{PKG}' />"
                f"<node text='Timers' package='{PKG}' />")
        dialog = ("<node text='Send bug report?' "
                  "package='com.android.systemui' />")
        # The walk's capture order: relaunch home, the press lands on the
        # dialog (no app nodes), then the return and the next press see home.
        texts = [home, dialog, home, home]

        def fake_text(_dev):
            return texts.pop(0) if texts else home

        keys = mock.patch("explore.KEYS", (("DOWN", 20), ("UP", 19)))
        keys.start()
        self.addCleanup(keys.stop)
        with mock.patch("time.sleep"), \
                mock.patch.object(Device, "uiautomator_text", fake_text):
            path, gap = self.run_roam(keymap_path=None)
        self.assertEqual(gap.screens, 1)
        self.assertIn("1 capture(s) showed no app nodes: screen identity "
                      "unmeasured", gap.notes)
        bundle = read_bundle(path)
        self.assertEqual(len(bundle.shots), 2)
        # The dialog's screenshot is in the bundle -- evidence, not a state.
        dialog_shots = [s for s in bundle.shots if s.route == "send-bug-report"]
        self.assertEqual(len(dialog_shots), 1)
        self.assertTrue((path / "shots" / dialog_shots[0].name)
                        .read_bytes().startswith(b"PNG-"))


class RoamNavAbsenceTest(RoamFixture, unittest.TestCase):
    def test_a_root_where_no_nav_when_resolves_is_unmeasured_not_zero(self):
        """A mistyped --app-root: a directory `is_dir()` accepts, but the nav
        reader's source glob matches nothing. `({}, ())` is indistinguishable
        from "the app declares no routes", so the zero is an absence and must
        read as one -- never a confident "measured: 0 declared route(s)"."""
        app_root = self.tmp / "empty-app"
        app_root.mkdir()
        keys = mock.patch("explore.KEYS", (("DOWN", 20), ("UP", 19)))
        keys.start()
        self.addCleanup(keys.stop)
        with mock.patch("time.sleep"):
            _path, gap = self.run_roam(app_root=app_root, keymap_path=None)
        joined = " ".join(gap.notes)
        self.assertIn(f"no nav `when` resolved under {app_root}", joined)
        self.assertIn("declared routes unmeasured", joined)
        self.assertNotIn("measured: 0 declared route(s)", report(gap))


class RoamDeviceErrorTest(RoamFixture, unittest.TestCase):
    """A device error mid-walk is a truncated partial walk, not a lost one:
    the bundle is still written and the report names what cut the walk off."""

    def test_the_partial_walk_reaches_the_bundle_and_the_report(self):
        real = Device.uiautomator_text
        calls = {"n": 0}

        def dying(dev_self):
            calls["n"] += 1
            if calls["n"] > 4:
                raise DeviceError("adb shell uiautomator dump exited 1: "
                                  "device offline")
            return real(dev_self)

        keys = mock.patch("explore.KEYS", (("DOWN", 20), ("UP", 19)))
        keys.start()
        self.addCleanup(keys.stop)
        with mock.patch("time.sleep"), \
                mock.patch.object(Device, "uiautomator_text", dying):
            path, gap = self.run_roam(keymap_path=None)
        self.assertTrue(path.exists())
        joined = " ".join(gap.notes)
        self.assertIn("walk truncated: device error:", joined)
        self.assertIn("device offline", joined)
        # The partial walk is the result: the states reached before the
        # device died, and a bundle written from them.
        self.assertEqual(gap.screens, 2)
        self.assertEqual(len(read_bundle(path).shots), 2)

    def test_a_logcat_failure_does_not_lose_the_walk(self):
        """The same class of failure one call later: adb dies at the logcat
        step. The walk is not the casualty -- the bundle is written and the
        report says the logcat is missing and why."""

        def dying_logcat(_dev, since=None):
            raise DeviceError("adb logcat exited 1: device offline")

        keys = mock.patch("explore.KEYS", (("DOWN", 20), ("UP", 19)))
        keys.start()
        self.addCleanup(keys.stop)
        with mock.patch("time.sleep"), \
                mock.patch.object(Device, "logcat", dying_logcat):
            path, gap = self.run_roam(keymap_path=None)
        self.assertTrue(path.exists())
        self.assertIn("logcat unavailable: adb logcat exited 1: device offline",
                      gap.notes)


class RoamEndToEndTest(unittest.TestCase):
    """One walk over the fake adb: the bundle must read back as a run bundle,
    and the gap must count what it measured and refuse to claim what it did
    not.
    """

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        runs = mock.patch.object(appstate, "RUNS_DIR", cls.tmp / "runs")
        runs.start()
        cls.addClassCleanup(runs.stop)
        keymap = cls.tmp / "keymap.json"
        # Only DOWN is measured on this handset; the UP presses the walk
        # makes are then presses outside the measured key surface.
        keymap.write_text(json.dumps({"DPAD_DOWN": "0x6c"}))
        # The walk's key set is Task 3's business; two keys keep this test to
        # a handful of adb subprocesses.
        keys = mock.patch("explore.KEYS", (("DOWN", 20), ("UP", 19)))
        keys.start()
        cls.addClassCleanup(keys.stop)
        with mock.patch("time.sleep"):
            cls.out, cls.gap = roam(
                app="Clock", app_root=app_root_with(NAV), pkg=PKG,
                activity="MainActivity", out=cls.tmp / "runs" / "run-1",
                adb=fake_adb(cls.tmp), serial="EM1", keymap_path=keymap)
        cls.bundle = read_bundle(cls.out)

    def test_the_bundle_reads_back_as_a_run_bundle(self):
        self.assertEqual(self.bundle.meta.app, "Clock")
        self.assertEqual(self.bundle.meta.source, "roamer")
        self.assertEqual(self.bundle.meta.device, "EM1")
        self.assertEqual(len(self.bundle.shots), 2)
        self.assertEqual(len(self.bundle.keys), 4)

    def test_keys_are_attributed_to_the_screen_after_the_press(self):
        # Review Focus 3: DOWN pressed on the first screen lands on the
        # second, and the key event is attributed to what the press reached
        # (by its display label; identity is the app view hierarchy).
        self.assertEqual(self.bundle.keys[0].route, "clock-settings")

    def test_the_gap_counts_what_it_measured_and_claims_no_route_coverage(self):
        """The fake app declares Home/NowPlaying/Settings and shows screens
        labelled clock-timers-alarms/clock-settings. No name join can know
        which route is which, so nothing may be called unreached -- the
        report counts screens, presses and declared routes instead."""
        self.assertEqual(self.gap.declared, ("Home", "NowPlaying", "Settings"))
        self.assertEqual(self.gap.reached, ("clock-settings",
                                            "clock-timers-alarms"))
        self.assertEqual(self.gap.screens, 2)
        self.assertEqual(self.gap.pressed, 4)
        self.assertEqual(self.gap.unpressed, 0)
        self.assertNotIn("UNREACHED", report(self.gap))

    def test_the_notes_say_what_was_not_measured_or_resolved(self):
        joined = " ".join(self.gap.notes)
        # Screen.Maybe is a conditional branch: excluded from declared and
        # unreached alike, and counted so the reader knows.
        self.assertIn("1 nav branch(es) left unresolved", joined)
        self.assertIn("Maybe", joined)
        # Two UP presses on a key the measured keymap does not cover.
        self.assertIn("2 press(es) on keys the measured keymap does not cover", joined)
        # app_root is not a git checkout here: the build is said to be
        # unknown, never implied to be known.
        self.assertIn("build_sha unknown", joined)
        self.assertTrue(any("route coverage NOT MEASURED" in n
                            for n in self.gap.notes))


class RoamCliTest(unittest.TestCase):
    """The `roam` subcommand: the gap report a human sees, and a refusal that
    exits non-zero rather than warning.
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        patch = mock.patch.object(appstate, "RUNS_DIR", self.tmp / "runs")
        patch.start()
        self.addCleanup(patch.stop)
        self.args = ["roam", "--app", "Clock", "--app-root",
                     str(app_root_with(NAV)), "--pkg", PKG,
                     "--activity", "MainActivity",
                     "--out", str(self.tmp / "runs" / "run-1"),
                     "--adb", str(fake_adb(self.tmp)), "--serial", "EM1"]

    def test_a_refusal_is_reported_and_exits_non_zero(self):
        err = StringIO()
        self.args[self.args.index("--app-root") + 1] = str(self.tmp / "no-such-app")
        with mock.patch("sys.stderr", err):
            # an app root that does not exist: a refusal that still stands.
            # (An absent keymap is no longer one -- see
            # test_an_absent_keymap_is_stated_not_refused.)
            rc = main(self.args)
        self.assertEqual(rc, 1)
        self.assertIn("refused", err.getvalue())
        self.assertFalse((self.tmp / "runs").exists())

    def test_the_report_claims_no_route_coverage(self):
        """The CLI report a human reads: the measured counts, and -- in
        words that cannot be mistaken for a measurement -- the boundary of
        the instrument. No `UNREACHED <route>` line, ever: those lines were
        name-coincidence guesses dressed as coverage.
        """
        keymap = self.tmp / "keymap.json"
        keymap.write_text(json.dumps({"DPAD_DOWN": "0x6c"}))
        out = StringIO()
        keys = mock.patch("explore.KEYS", (("DOWN", 20), ("UP", 19)))
        keys.start()
        self.addCleanup(keys.stop)
        with mock.patch("time.sleep"), mock.patch("sys.stdout", out):
            rc = main(self.args + ["--keymap", str(keymap)])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertNotIn("UNREACHED", text)
        self.assertIn("NOT MEASURED", text)
        self.assertIn("measured:", text)
        self.assertIn("note: 1 nav branch(es) left unresolved", text)

    def test_the_step_bound_is_a_cli_knob(self):
        """A walk can be lengthened without editing code: --max-steps
        reaches the walk, and the report names the bound it hit and what
        that cost."""
        out = StringIO()
        keys = mock.patch("explore.KEYS", (("DOWN", 20), ("UP", 19)))
        keys.start()
        self.addCleanup(keys.stop)
        with mock.patch("time.sleep"), mock.patch("sys.stdout", out):
            rc = main(self.args + ["--max-steps", "1"])
        self.assertEqual(rc, 0)
        self.assertIn("walk truncated: step bound 1 reached; "
                      "3 state/key pair(s) left untried",
                      out.getvalue())

    def test_the_time_bound_is_a_cli_knob(self):
        out = StringIO()
        keys = mock.patch("explore.KEYS", (("DOWN", 20), ("UP", 19)))
        keys.start()
        self.addCleanup(keys.stop)
        with mock.patch("time.sleep"), mock.patch("sys.stdout", out):
            rc = main(self.args + ["--max-s", "0.01"])
        self.assertEqual(rc, 0)
        self.assertIn("walk truncated: time bound", out.getvalue())

    def test_a_device_error_is_named_not_traced(self):
        """The device dies at the very first capture: nothing to preserve,
        but the caller gets a named error and a non-zero exit -- never a raw
        traceback out of an instrument that could not see the app."""

        def dying(_dev):
            raise DeviceError("adb shell uiautomator dump exited 1: "
                              "device offline")

        err = StringIO()
        with mock.patch.object(Device, "uiautomator_text", dying), \
                mock.patch("time.sleep"), mock.patch("sys.stderr", err):
            rc = main(self.args)
        self.assertEqual(rc, 1)
        self.assertIn("device error:", err.getvalue())
        self.assertIn("device offline", err.getvalue())


if __name__ == "__main__":
    unittest.main()
