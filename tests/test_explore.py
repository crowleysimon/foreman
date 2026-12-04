import hashlib
import unittest

from device import DeviceError
from explore import (Screen, capture_screen, derive_label, png_key, reset,
                     screen_key)


class FakeDevice:
    """Records calls; returns canned bytes. Not a Device — explore is
    typed against the interface it uses, which is what makes this possible."""
    def __init__(self):
        self.calls = []
        self.png = b"\x89PNG-one"
        self.text = "<node text='Home' />"

    def screencap(self):
        self.calls.append("screencap")
        return self.png

    def uiautomator_text(self):
        self.calls.append("uiautomator")
        return self.text

    def force_stop(self, pkg):
        self.calls.append(("force_stop", pkg))

    def launch(self, pkg, activity):
        self.calls.append(("launch", pkg, activity))


class CaptureTest(unittest.TestCase):
    def test_a_screen_carries_the_png_and_the_text(self):
        s = capture_screen(FakeDevice())
        self.assertEqual(s.label, "home")
        self.assertTrue(s.png.startswith(b"\x89PNG"))
        self.assertIn("Home", s.text)

    def test_without_a_package_the_key_falls_back_to_the_image_hash(self):
        s = capture_screen(FakeDevice())
        self.assertEqual(screen_key(s), hashlib.sha256(b"\x89PNG-one").hexdigest())


class IdentityTest(unittest.TestCase):
    """Screen identity is the app's own view hierarchy -- the measured fix.

    Measured on Clock (emulator-5554, 2026-10-01): seven captures of five
    real screens gave seven pixel hashes but exactly five app-hierarchy
    hashes. Two frames of one screen differed in pixels (render jitter, a
    focus highlight, the nav pill animating) while the app's `<node>` tags
    were byte-identical; every real navigation changed them. Pixels
    over-count screens -- the walk reported 4 distinct screens where about
    2 were real -- and burn the search budget on phantom states.
    """

    def capture(self, png, text, pkg="pkg"):
        d = FakeDevice()
        d.png, d.text = png, text
        return capture_screen(d, 0, pkg)

    def test_two_frames_of_one_screen_are_one_key(self):
        """The measured failure: same screen, different pixels."""
        a = self.capture(b"\x89PNG-frame-1",
                         "<node text='Clock' package='pkg' bounds='[0,0][4,4]' />")
        b = self.capture(b"\x89PNG-frame-2",
                         "<node text='Clock' package='pkg' bounds='[0,0][4,4]' />")
        self.assertNotEqual(a.png, b.png)   # premise: the pixels differ
        self.assertEqual(screen_key(a), screen_key(b))

    def test_a_genuine_hierarchy_change_is_a_different_key(self):
        """The premise, reversed: the same pixels, a different screen."""
        a = self.capture(b"\x89PNG-one",
                         "<node text='Clock' package='pkg' bounds='[0,0][4,4]' />")
        b = self.capture(b"\x89PNG-one",
                         "<node text='Clock' package='pkg' bounds='[0,4][4,8]' />")
        self.assertEqual(a.png, b.png)      # premise: the pixels match
        self.assertNotEqual(screen_key(a), screen_key(b))

    def test_the_key_is_the_sha256_of_the_app_node_tags(self):
        """The definition: the app's `<node>` tags, as they are."""
        tag = "<node text='Clock' package='pkg' bounds='[0,0][4,4]' />"
        s = self.capture(b"\x89PNG-x",
                         tag + "<node text='12:00' package='com.android.systemui' />")
        self.assertEqual(screen_key(s), hashlib.sha256(tag.encode()).hexdigest())

    def test_text_and_bounds_are_part_of_identity(self):
        """Do not strip the nodes. A stripped hierarchy was measured too
        coarse: it could not tell a focused row from an unfocused one (same
        text, same structure, the bounds and state differing) and missed a
        real navigation entirely."""
        base = "<node text='Alarm' package='pkg' bounds='[0,0][4,4]' />"
        moved = "<node text='Alarm' package='pkg' bounds='[0,9][4,13]' />"
        renamed = "<node text='Alarm 2' package='pkg' bounds='[0,0][4,4]' />"
        self.assertNotEqual(screen_key(self.capture(b"p", base)),
                            screen_key(self.capture(b"p", moved)))
        self.assertNotEqual(screen_key(self.capture(b"p", base)),
                            screen_key(self.capture(b"p", renamed)))

    def test_another_packages_churn_is_not_the_app_state(self):
        """The status bar ticks and the nav pill animates in other packages'
        nodes; neither is the app moving to a new screen."""
        app = "<node text='Clock' package='pkg' bounds='[0,0][4,4]' />"
        a = self.capture(b"p1",
                         app + "<node text='12:00' package='com.android.systemui' />")
        b = self.capture(b"p2",
                         app + "<node text='12:01' package='com.android.systemui' />")
        self.assertEqual(screen_key(a), screen_key(b))

    def test_a_capture_with_no_app_nodes_is_marked_unmeasured_not_identified(self):
        """THE TEST WHOSE ABSENCE LET THE UNDER-COUNT THROUGH. A dump with
        zero nodes of `pkg` hashes nothing -- and a shared constant identity
        over "the app is not on screen" is a confident measurement of screens
        the instrument never saw: the crash dialog, the launcher, a
        permission prompt and a black frame all became ONE state, the walk
        reported "measured: 1 distinct screen(s)" over an app it never saw,
        and `_return_to` verified a relaunch showing a *different* unseeable
        screen as reproduced. The tool's own kill-shot: the app crashes
        mid-walk and a crash makes it blind and confident. Such a capture is
        marked unmeasured -- key `""`, never a hash -- and explore keeps it
        out of `seen` while the report counts it. A crash dialog is evidence:
        the screenshot is kept, the identity is not invented.
        """
        blank = self.capture(b"p-blank", "")
        sysui = self.capture(b"p-sysui",
                             "<node text='Send bug report?' "
                             "package='com.android.systemui' />")
        # Marked unmeasured -- the empty key, not one shared sha256.
        self.assertEqual(screen_key(blank), "")
        self.assertEqual(screen_key(sysui), "")
        self.assertNotEqual(screen_key(blank),
                            hashlib.sha256(b"").hexdigest())

    def test_a_gt_inside_a_quoted_attribute_does_not_end_the_node_tag(self):
        """Android's dumper escapes `<` and `&` in attribute values but not
        `>`, so a raw `>` inside quotes is real data. Scanning tags to the
        first `>` truncated `text="a > b"` at the `>` inside the value --
        two genuinely different screens hashed identically and the walk
        under-explored."""
        tag = "<node package='pkg' text='a > b' />"
        a = self.capture(b"p", tag)
        b = self.capture(b"p", "<node package='pkg' text='a > c' />")
        self.assertNotEqual(screen_key(a), screen_key(b))
        # the whole tag is the identity, the `>` inside the value included
        self.assertEqual(screen_key(a), hashlib.sha256(tag.encode()).hexdigest())


class LabelTest(unittest.TestCase):
    """A label names the screen, not the app."""

    def test_two_screens_sharing_the_app_title_get_different_labels(self):
        """The Clock evidence: "Clock" is in the title bar of every screen, so
        the first token named the app and three genuinely different screens
        all became `clock`. The *body* text is what differs; a label takes a
        few distinctive tokens instead of the first one. It stays a display
        name -- identity is still the key, never a label.
        """
        home = derive_label(
            "<node text='Clock' /><node text='Timers' /><node text='Alarms' />"
            "<node text='Stopwatch' /><node text='Call' />"
            "<node text='New alarm' />")
        settings = derive_label(
            "<node text='Clock' /><node text='Settings' />")
        self.assertEqual(home, "clock-timers-alarms")
        self.assertEqual(settings, "clock-settings")
        self.assertNotEqual(home, settings)

    def test_a_label_still_falls_back_when_the_text_says_nothing(self):
        self.assertEqual(derive_label("<node />", 7), "state-7")


class ResetTest(unittest.TestCase):
    """Review Focus 4 — the device is left on the first screen."""

    def test_reset_force_stops_then_launches_in_that_order(self):
        d = FakeDevice()
        reset(d, "com.crowleysimon.clock", "MainActivity", settle_s=0)
        kinds = [c[0] if isinstance(c, tuple) else c for c in d.calls]
        self.assertEqual(kinds.index("force_stop") < kinds.index("launch"), True)

    def test_reset_returns_the_first_screen(self):
        s = reset(FakeDevice(), "pkg", "MainActivity", settle_s=0)
        # The label names the screen ("Home" is on it), not the journey
        # ("launch") that reached it.
        self.assertEqual(s.label, "home")
        self.assertIn("Home", s.text)

    def test_reset_captures_after_the_launch(self):
        d = FakeDevice()
        reset(d, "pkg", "MainActivity", settle_s=0)
        kinds = [c[0] if isinstance(c, tuple) else c for c in d.calls]
        self.assertTrue(kinds.index("launch") < kinds.index("screencap"))


from explore import KEYS, Walk, explore


class ScriptedDevice:
    """A tiny app with three screens and two keys. Deterministic."""
    GRAPH = {
        "home": {"DOWN": "list", "UP": "home"},
        "list": {"DOWN": "detail", "UP": "home"},
        "detail": {"DOWN": "detail", "UP": "list"},
    }
    NAMES = {"home": "Home", "list": "NowPlaying", "detail": "Settings"}

    def __init__(self):
        self.state = "home"
        self.log = []

    def force_stop(self, pkg):
        self.state = "home"

    def launch(self, pkg, activity):
        self.state = "home"

    def screencap(self):
        return b"PNG-" + self.state.encode()

    def uiautomator_text(self):
        return f"<node text='{self.NAMES[self.state]}' package='pkg' />"

    def keyevent(self, code):
        self.log.append(code)
        name = next((n for n, c in KEYS if c == code), None)
        self.state = self.GRAPH[self.state].get(name, self.state)


class ExploreTest(unittest.TestCase):
    def walk(self, **kw):
        return explore(ScriptedDevice(), "pkg", "MainActivity",
                       settle_s=0, **kw)

    def test_finds_every_reachable_state(self):
        w = self.walk()
        # The fixture reaches exactly three states. Their names are the fake
        # device's internals and unknowable here; what is knowable is the
        # count, and that they are genuinely different screens -- identity is
        # the key, not a label.
        self.assertEqual(len(w.states), 3)
        self.assertEqual(len({screen_key(s) for s in w.states}), 3)

    def test_states_are_deduped_by_their_key(self):
        w = self.walk()
        # The walk revisits screens constantly; each distinct screen is kept
        # exactly once, whatever it ends up being called.
        self.assertGreater(len(w.steps), len(w.states))
        self.assertEqual(len(w.states), 3)
        self.assertEqual(len({screen_key(s) for s in w.states}), 3)

    def test_a_step_records_the_screen_it_led_to(self):
        w = self.walk()
        # Every press landed on a screen the walk kept as a state, and every
        # state was led to by some press. (Saying `s.after` is non-empty
        # proves nothing: derive_label never returns empty.)
        self.assertEqual({screen_key(s.screen) for s in w.steps},
                         {screen_key(s) for s in w.states})
        self.assertTrue(any(s.after != s.before for s in w.steps))

    def test_the_bound_stops_the_walk(self):
        """Review Focus 5 — bounded, and honest about it."""
        w = self.walk(max_steps=2)
        self.assertTrue(w.truncated)
        self.assertLessEqual(len(w.steps), 2)

    def test_a_truncated_walk_still_reports_what_it_saw(self):
        w = self.walk(max_steps=2)
        # The bound buys exactly two presses: DOWN to the list, UP back home.
        # Two states seen, and the walk says why it stopped.
        self.assertEqual(len(w.distinct), 2)
        self.assertTrue(w.reason)

    def test_the_time_bound_stops_the_walk_too(self):
        ticks = iter(range(0, 1000, 100))
        w = self.walk(clock=lambda: next(ticks), max_s=10.0)
        self.assertTrue(w.truncated)

    def test_the_truncation_reason_names_the_pairs_the_bound_left_untried(self):
        """"The walk ran out of budget" and "the app does not reach that
        screen" are different facts, and the report must not make them look
        alike. The reason names the bound it hit and how many state/key
        pairs went untried because of it: the pairs in neither `steps` nor
        `untried`, over the states the walk had already discovered."""
        w = self.walk(max_steps=2)
        self.assertTrue(w.truncated)
        self.assertIn("step bound 2 reached", w.reason)
        casualties = len(w.states) * len(KEYS) - len(w.steps) - len(w.untried)
        self.assertGreater(casualties, 0)
        self.assertIn(f"{casualties} state/key pair(s) left untried", w.reason)

    def test_the_same_key_is_not_tried_twice_from_one_state(self):
        w = self.walk()
        # In identity space: a label may be shared by two screens, so the
        # pair is (state hash, key) -- (label, key) would false-fail when
        # labels collide and false-pass when `tried` is keyed on labels.
        pairs = [(s.before_key, s.key) for s in w.steps]
        self.assertEqual(len(pairs), len(set(pairs)))

    def test_a_self_loop_does_not_inflate_the_state_count(self):
        """Review Focus 2 — a ticking screen is not a new state."""
        w = self.walk()
        self.assertEqual(len(w.states), 3)


class TwinLabelDevice:
    """Two genuinely different screens that show the same title -- and, like
    the measured focused row, differ only in the view hierarchy (the bounds),
    not in what is read out. derive_label gives them one label between them;
    identity still sees two states. Deterministic, like ScriptedDevice."""
    GRAPH = {
        "front": {"DOWN": "back"},
        "back": {"DOWN": "back", "UP": "front"},
    }
    NAMES = {"front": "Home", "back": "Home"}
    BOUNDS = {"front": "[0,0][4,4]", "back": "[0,4][4,8]"}

    def __init__(self):
        self.state = "front"

    def force_stop(self, pkg):
        self.state = "front"

    def launch(self, pkg, activity):
        self.state = "front"

    def screencap(self):
        return b"PNG-" + self.state.encode()

    def uiautomator_text(self):
        return (f"<node text='{self.NAMES[self.state]}' package='pkg' "
                f"bounds='{self.BOUNDS[self.state]}' />")

    def keyevent(self, code):
        name = next((n for n, c in KEYS if c == code), None)
        self.state = self.GRAPH[self.state].get(name, self.state)


class TwinLabelTest(unittest.TestCase):
    """Two states, one label. This is what distinguishes key-keyed `tried`
    from label-keyed `tried`: under label-keying the second state's keys are
    skipped as already-tried from the first, and the walk never presses them."""

    def test_keys_are_tried_per_state_even_when_labels_collide(self):
        w = explore(TwinLabelDevice(), "pkg", "MainActivity", settle_s=0)
        # Premise: one label between the states, two distinct screens.
        self.assertEqual(len(w.states), 2)
        self.assertEqual(len({s.label for s in w.states}), 1)
        self.assertEqual(len({screen_key(s) for s in w.states}), 2)
        # In identity space, every key was actually pressed from every state
        # -- an assertion label space cannot express (the (label, key) pairs
        # collide even though no key was tried twice from any state).
        pressed = {(s.before_key, s.key) for s in w.steps}
        self.assertEqual(len(w.steps), len(pressed))
        self.assertEqual(len(pressed), len(w.states) * len(KEYS))
        self.assertEqual({screen_key(s) for s in w.states},
                         {k for k, _ in pressed})


class PickyRelaunchDevice:
    """Once touched, the app relaunches onto a different screen than the one
    under test — a restored tab, a dialog. The replay cannot be verified, so
    the walk must say it could not press, not pretend it tried."""
    GRAPH = {
        "home": {"DOWN": "list"},
        "list": {"UP": "home"},
        "banner": {"DOWN": "list"},
    }
    NAMES = {"home": "Home", "list": "NowPlaying", "banner": "Splash"}

    def __init__(self):
        self.state = "home"
        self.touched = False

    def force_stop(self, pkg):
        pass

    def launch(self, pkg, activity):
        self.state = "banner" if self.touched else "home"

    def screencap(self):
        return b"PNG-" + self.state.encode()

    def uiautomator_text(self):
        return f"<node text='{self.NAMES[self.state]}' package='pkg' />"

    def keyevent(self, code):
        self.touched = True
        name = next((n for n, c in KEYS if c == code), None)
        self.state = self.GRAPH[self.state].get(name, self.state)


class UntriedTest(unittest.TestCase):
    """A press the walk could not make is reported. Never burned into `tried`
    as if it had been tried, never recorded as a step it did not take."""

    def walk(self):
        return explore(PickyRelaunchDevice(), "pkg", "MainActivity",
                       settle_s=0)

    def test_a_press_the_walk_could_not_make_is_reported(self):
        w = self.walk()
        pressed = {(s.before_key, s.key) for s in w.steps}
        self.assertTrue(w.untried)
        for u in w.untried:
            # A refusal is not a trial ...
            self.assertNotIn((u.state, u.key), pressed)
            # ... and the entry says why, in identity space.
            self.assertNotEqual(screen_key(u.landed), u.state)
            self.assertTrue(u.reason)
            self.assertTrue(u.label)
            # The landing screen is kept whole -- not a nameless hash. Its
            # screenshot is the evidence of where the app actually put the
            # device when it failed to reproduce the screen under test.
            self.assertIsInstance(u.landed, Screen)
            self.assertTrue(u.landed.png)
            self.assertTrue(u.landed.label)

    def test_a_refusal_is_a_different_fact_from_a_bound_casualty(self):
        """A pair that could not be pressed because the relaunch would not
        reproduce the screen is named in `untried`, for its own recorded
        reason. Only the pairs the bound itself stopped are counted in the
        reason's number -- counting them together would make "the app
        refuses to relaunch here" look like "the walk ran out of budget"."""
        w = explore(PickyRelaunchDevice(), "pkg", "MainActivity",
                    settle_s=0, max_steps=3)
        self.assertTrue(w.truncated)
        self.assertTrue(w.untried)
        casualties = len(w.states) * len(KEYS) - len(w.steps) - len(w.untried)
        self.assertIn(f"{casualties} state/key pair(s) left untried", w.reason)
        # The count excludes the refusals, which are reported on their own.
        self.assertLess(casualties, len(w.states) * len(KEYS) - len(w.steps))

    def test_nothing_is_silently_dropped(self):
        w = self.walk()
        self.assertFalse(w.truncated)
        pressed = {(s.before_key, s.key) for s in w.steps}
        reported = pressed | {(u.state, u.key) for u in w.untried}
        expect = {(screen_key(s), name)
                  for s in w.states for name, _ in KEYS}
        # Every state/key pair is either pressed or reported untried, so
        # "was this key tried from that state?" always has an answer.
        self.assertEqual(reported, expect)


class VirtualClock:
    """Time the test owns: only `sleep` moves it, so the only thing that
    advances device time is the walk's own settling."""
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


class SlowRenderDevice:
    """A device whose screen is still rendering after launch: during the
    render every capture sees a new frame -- one per frame of device time,
    four in all -- and the frame stabilises only once RENDER_S has passed.
    Device time moves only when the walk sleeps, so a walk that settles too
    briefly captures mid-render, and one state looks like several. One
    screen, no navigation: keyevent does nothing, so every press lands back
    on the settled frame."""
    RENDER_S = 1.0   # the render outlasts the old 0.6s settle default
    FRAME_S = 0.25   # a new frame per 0.25s: early captures all differ

    def __init__(self, clock):
        self.clock = clock
        self.launched_at = None

    def force_stop(self, pkg):
        self.launched_at = None

    def launch(self, pkg, activity):
        self.launched_at = self.clock.now()

    def screencap(self):
        age = self.clock.now() - self.launched_at
        if age >= self.RENDER_S:
            return b"PNG-settled"
        return f"PNG-rendering-{int(age / self.FRAME_S)}".encode()

    def uiautomator_text(self):
        return "<node text='Clock' package='pkg' />"

    def keyevent(self, code):
        pass


class SettlingTest(unittest.TestCase):
    """Measured on the emulator: at the old 0.6s settle default the screen
    is still rendering, two captures of the same state land on different
    frames, and _return_to refuses every key as unreproducible. The property
    under test is not the constant: a screen that takes longer to settle
    than the old default must still be captured settled."""

    def walk(self, **kw):
        self.clock = VirtualClock()
        dev = SlowRenderDevice(self.clock)
        return explore(dev, "pkg", "MainActivity",
                       clock=self.clock.now, sleep=self.clock.sleep, **kw)

    def test_a_screen_slower_to_settle_than_the_old_default_is_captured_settled(self):
        w = self.walk()  # the default settle_s, whatever it is
        # The premise: the fixture's render outlasts the old 0.6s default,
        # so this test would have caught the race it was measured from.
        self.assertGreater(SlowRenderDevice.RENDER_S, 0.6)
        # Every screen the walk captured is the settled frame -- one state,
        # with every press recorded against it. Identity is the hierarchy
        # now, so the render race is asserted where it is observable: on the
        # pixels of the captured frame.
        self.assertEqual({s.png for s in w.states}, {b"PNG-settled"})
        self.assertEqual(len(w.states), 1)
        self.assertEqual(len(w.steps), len(KEYS))
        # Nothing was refused: the relaunch reproduced the screen every time.
        self.assertFalse(w.untried)

    def test_the_fixture_is_slow_enough_to_have_caught_the_old_default(self):
        # Fixture validity, not a spec: at the old 0.6s default the same
        # walk captures mid-render frames -- the race measured in the wild.
        w = self.walk(settle_s=0.6)
        self.assertNotEqual({s.png for s in w.states}, {b"PNG-settled"})


class JitterDevice:
    """One screen, a new frame on every capture: the pixels change while the
    app's view hierarchy stays byte-identical. No key navigates anywhere.
    The Clock walk's render jitter, focus highlight and nav-pill animation
    -- measured to differ between two frames of one screen. Deterministic,
    like ScriptedDevice."""
    def __init__(self):
        self.frames = 0

    def force_stop(self, pkg):
        pass

    def launch(self, pkg, activity):
        pass

    def screencap(self):
        self.frames += 1
        return f"PNG-frame-{self.frames}".encode()

    def uiautomator_text(self):
        return "<node text='Clock' package='pkg' bounds='[0,0][4,4]' />"

    def keyevent(self, code):
        pass


class FocusDevice:
    """Two genuinely different screens whose pixels are byte-identical and
    whose texts read the same: only the app's view hierarchy differs -- a
    focused row from an unfocused one, the case a stripped hierarchy was
    measured to miss. DOWN moves between them."""
    GRAPH = {
        "rows": {"DOWN": "focused"},
        "focused": {"DOWN": "focused", "UP": "rows"},
    }
    NODES = {
        "rows": "<node text='Alarms' package='pkg' bounds='[0,0][4,4]' />",
        "focused": "<node text='Alarms' package='pkg' bounds='[0,4][4,8]' />",
    }

    def __init__(self):
        self.state = "rows"

    def force_stop(self, pkg):
        self.state = "rows"

    def launch(self, pkg, activity):
        self.state = "rows"

    def screencap(self):
        return b"PNG-one-screen"

    def uiautomator_text(self):
        return self.NODES[self.state]

    def keyevent(self, code):
        name = next((n for n, c in KEYS if c == code), None)
        self.state = self.GRAPH[self.state].get(name, self.state)


class JitterIdentityTest(unittest.TestCase):
    """The measured failure as a walk: render jitter must not become states,
    and a real navigation must not disappear."""

    def test_render_jitter_is_one_screen(self):
        w = explore(JitterDevice(), "pkg", "MainActivity", settle_s=0)
        self.assertEqual(len(w.states), 1)
        # Every press landed on it, and nothing was refused as unreproducible
        # -- the relaunch reproduces the hierarchy even when it renders a
        # different frame.
        self.assertEqual(len(w.steps), len(KEYS))
        self.assertFalse(w.untried)

    def test_a_hierarchy_change_is_a_screen_even_when_the_pixels_match(self):
        w = explore(FocusDevice(), "pkg", "MainActivity", settle_s=0)
        self.assertEqual(len({s.png for s in w.states}), 1)  # premise: one frame
        self.assertEqual(len(w.states), 2)


class BlindScreensDevice:
    """The roamer's own kill-shot: the app crashes mid-walk and the
    foreground becomes a system dialog -- a dump with zero app nodes -- or
    the launcher or a permission prompt -- a dump with only the system's own
    nodes. Two genuinely different unseeable screens. Relaunch recovers, so
    the walk can go on from `home`. Deterministic, like ScriptedDevice."""
    GRAPH = {"home": {"DOWN": "crash", "STAR": "dialog"},
             "crash": {}, "dialog": {}}
    TEXTS = {
        "home": "<node text='Home' package='pkg' bounds='[0,0][4,4]' />",
        "crash": "",
        "dialog": "<node text='Send bug report?' "
                  "package='com.android.systemui' />",
    }

    def __init__(self):
        self.state = "home"

    def force_stop(self, pkg):
        self.state = "home"

    def launch(self, pkg, activity):
        self.state = "home"

    def screencap(self):
        return b"PNG-" + self.state.encode()

    def uiautomator_text(self):
        return self.TEXTS[self.state]

    def keyevent(self, code):
        name = next((n for n, c in KEYS if c == code), None)
        self.state = self.GRAPH[self.state].get(name, self.state)


class UnmeasuredIdentityTest(unittest.TestCase):
    """Zero app nodes is not a screen identity -- at walk level. The
    captures are marked unmeasured, kept as evidence, counted in the report
    -- and never collapse into one another or into a state."""

    def walk(self):
        return explore(BlindScreensDevice(), "pkg", "MainActivity",
                       settle_s=0)

    def test_a_capture_with_no_app_nodes_is_not_a_state(self):
        w = self.walk()
        # Just `home`: the crash dialog is not a screen the walk can name.
        self.assertEqual(len(w.states), 1)
        self.assertTrue(all(screen_key(s) for s in w.states))

    def test_two_different_unseeable_screens_do_not_become_one_state(self):
        w = self.walk()
        # The empty dump and the systemui-only dump are different screens
        # the instrument cannot identify -- each marked unmeasured, neither
        # given the other's identity, and neither a state.
        self.assertEqual(len(w.unmeasured), 2)
        self.assertEqual({s.png for s in w.unmeasured},
                         {b"PNG-crash", b"PNG-dialog"})
        self.assertEqual({screen_key(s) for s in w.unmeasured}, {""})

    def test_the_unseeable_captures_keep_their_screenshots(self):
        w = self.walk()
        for s in w.unmeasured:
            self.assertTrue(s.png)
            self.assertTrue(s.label)

    def test_the_walk_still_measures_the_presses_it_made(self):
        w = self.walk()
        self.assertEqual(len(w.steps), len(KEYS))


class BlindLaunchDevice:
    """The app is not on screen even at the first capture -- a permission
    prompt over a crashed app, a black frame. There is no state identity to
    explore from, and no press can verify one."""

    def force_stop(self, pkg):
        pass

    def launch(self, pkg, activity):
        pass

    def screencap(self):
        return b"PNG-prompt"

    def uiautomator_text(self):
        return ""

    def keyevent(self, code):
        pass


class BlindLaunchTest(unittest.TestCase):
    def test_a_walk_that_never_saw_the_app_reports_it(self):
        """Not "measured: 1 screen" and not a confident zero: the walk says
        screen identity was unmeasured and keeps the screenshot."""
        w = explore(BlindLaunchDevice(), "pkg", "MainActivity", settle_s=0)
        self.assertEqual(w.states, ())
        self.assertEqual(len(w.unmeasured), 1)
        self.assertEqual(w.unmeasured[0].png, b"PNG-prompt")
        self.assertTrue(w.truncated)
        self.assertIn("no app nodes", w.reason)


class DyingDevice(ScriptedDevice):
    """adb dies mid-walk: `uiautomator dump` fails after N captures. What
    the walk already saw must survive; the device's death is a fact about
    the walk's end, never a reason to lose it."""

    def __init__(self, dies_after):
        super().__init__()
        self.dies_after = dies_after
        self.dumped = 0

    def uiautomator_text(self):
        self.dumped += 1
        if self.dumped > self.dies_after:
            raise DeviceError("adb shell uiautomator dump exited 1: device offline")
        return super().uiautomator_text()


class DeviceErrorTest(unittest.TestCase):
    """The plan: "if the explorer times out, crashes mid-walk, or silently
    drops a state, the gap report must say 'reached 5 of 9'". Bounds
    preserved the partial walk; a device error used to propagate as a raw
    traceback and take twenty minutes of states, steps and screenshots with
    it, and no bundle was written. The partial Walk is the result now:
    truncated=True with the device error named."""

    def walk(self, **kw):
        return explore(DyingDevice(dies_after=4), "pkg", "MainActivity",
                       settle_s=0, **kw)

    def test_a_device_error_mid_walk_returns_the_partial_walk(self):
        w = self.walk()
        self.assertTrue(w.truncated)
        self.assertIn("device error:", w.reason)
        self.assertIn("device offline", w.reason)
        # The partial walk survives: the states and steps already measured,
        # with their screenshots.
        self.assertEqual(len(w.states), 2)
        self.assertEqual(len(w.steps), 2)
        self.assertTrue(all(s.png for s in w.states))

    def test_the_press_whose_capture_died_is_reported_not_dropped(self):
        """The press reached the device but its screen was never captured:
        its own recorded fact, never folded into the pairs the truncation
        left behind."""
        w = self.walk()
        dying = [u for u in w.untried if u.landed is None]
        self.assertEqual(len(dying), 1)
        self.assertIn("device error after the press", dying[0].reason)

    def test_the_truncation_names_the_pairs_it_left_behind(self):
        w = self.walk()
        left = len(w.states) * len(KEYS) - len(w.steps) - len(w.untried)
        self.assertIn(f"{left} state/key pair(s) left untried", w.reason)
