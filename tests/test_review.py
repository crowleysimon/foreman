import tempfile
import unittest
from pathlib import Path

import harness
import appstate
from bundle import read_bundle, shot_id, write_bundle
from decisions import DecisionStore
from diff import diff_bundles
from review import ReviewSession


def build_session(self_dir: Path, second: bool = False):
    root = self_dir / ("run-2" if second else "run-1")
    harness.build_sample(root)
    return root


class ReviewSessionTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        appstate.DECISIONS_DIR = self.dir / "decisions"
        self.r1 = build_session(self.dir)
        self.b1 = read_bundle(self.r1)
        self.store = DecisionStore("run-1")

    def session(self):
        return ReviewSession("run-1", self.b1, diff_bundles(None, self.b1), self.store)

    def test_first_run_surfaces_every_shot(self):
        s = self.session()
        self.assertEqual(len(s.items()), 3)

    def test_navigation_advances_and_stops_at_the_end(self):
        s = self.session()
        self.assertEqual(s.current().shot.index, 1)
        s.advance()
        self.assertEqual(s.current().shot.index, 2)
        s.advance()
        s.advance()
        self.assertEqual(s.current().shot.index, 3)

    def test_retreat_goes_back(self):
        s = self.session()
        s.advance()
        s.retreat()
        self.assertEqual(s.current().shot.index, 1)

    def test_apply_records_a_decision(self):
        s = self.session()
        d = s.apply("clean", "", at="2026-09-30T10:05:00Z")
        self.assertEqual(d.kind, "clean")
        self.assertEqual(d.shot_id, shot_id("run-1", self.b1.shots[0]))
        self.assertEqual(self.store.for_shot(d.shot_id).kind, "clean")

    def test_apply_does_not_move_the_cursor_implicitly(self):
        s = self.session()
        s.apply("clean", "", at="t")
        self.assertEqual(s.current().shot.index, 1)

    def test_progress_counts_decided_items(self):
        s = self.session()
        self.assertEqual(s.progress(), (0, 3))
        s.apply("clean", "", at="t")
        self.assertEqual(s.progress(), (1, 3))

    def test_re_deciding_an_item_replaces_the_decision(self):
        s = self.session()
        s.apply("dismiss", "First guess at why this is not a defect at all.")
        s.apply("confirm", "Actually it is a defect, and here is the detail.")
        self.assertEqual(self.store.for_shot(s.current().shot_id).kind, "confirm")
        self.assertEqual(len(self.store.all()), 1)

    def test_unchanged_items_are_hidden_until_asked_for(self):
        """The whole point of 'only what changed'."""
        root2 = build_session(self.dir, second=True)
        b2 = read_bundle(root2)
        s = ReviewSession("run-2", b2, diff_bundles(self.b1, b2), DecisionStore("run-2"))
        self.assertEqual(len(s.items()), 0)
        self.assertEqual(len(s.items(show_unchanged=True)), 3)

    def test_changed_items_come_before_unchanged(self):
        root2 = build_session(self.dir, second=True)
        harness.write_bundle_at(
            root2,
            shots=harness.sample_shots(3) + [("0004-queue.png", harness.PNG_1PX, "Queue")],
            routes=["Home", "NowPlaying", "Search", "Settings", "Stats", "Queue"],
        )
        b2 = read_bundle(root2)
        s = ReviewSession("run-2", b2, diff_bundles(self.b1, b2), DecisionStore("run-2"))
        shown = s.items(show_unchanged=True)
        self.assertEqual([i.changed for i in shown], [True, False, False, False])
        self.assertEqual(shown[0].shot.route, "Queue")

    def test_removed_route_surfaces_as_review_item(self):
        """A dropped route is exactly the regression this QA loop hunts."""
        # run-1 has Queue, run-2 drops it
        harness.write_bundle_at(
            self.dir / "run-x1",
            shots=harness.sample_shots(3) + [("0004-queue.png", harness.PNG_1PX, "Queue")],
            routes=["Home", "NowPlaying", "Search", "Settings", "Stats", "Queue"],
        )
        harness.build_sample(self.dir / "run-x2")
        b1 = read_bundle(self.dir / "run-x1")
        b2 = read_bundle(self.dir / "run-x2")
        store = DecisionStore("run-x2")
        s = ReviewSession("run-x2", b2, diff_bundles(b1, b2), store, prev_bundle=b1)
        items = s.items()
        removed = [i for i in items if i.removed]
        self.assertEqual(len(removed), 1)
        self.assertEqual(removed[0].shot.route, "Queue")

    def test_removed_items_visible_without_show_unchanged(self):
        """Removed items must appear by default (they are attention items)."""
        harness.write_bundle_at(
            self.dir / "run-y1",
            shots=harness.sample_shots(3) + [("0004-queue.png", harness.PNG_1PX, "Queue")],
            routes=["Home", "NowPlaying", "Search", "Settings", "Stats", "Queue"],
        )
        harness.build_sample(self.dir / "run-y2")
        b1 = read_bundle(self.dir / "run-y1")
        b2 = read_bundle(self.dir / "run-y2")
        store = DecisionStore("run-y2")
        s = ReviewSession("run-y2", b2, diff_bundles(b1, b2), store, prev_bundle=b1)
        items = s.items()  # show_unchanged=False
        removed = [i for i in items if i.removed]
        self.assertEqual(len(removed), 1, "removed item must be visible without show_unchanged")

    def test_removal_does_not_flag_unrelated_route_as_changed(self):
        """Removing a trailing route must not flag remaining routes as changed.

        When the removed shot has the highest index, no renumbering occurs and
        diff_bundles returns no changed items — so changed_ids must stay empty.
        """
        # run-1 has Queue as the last shot (index 4); run-2 drops it.
        # No renumbering occurs, so diff.changed is empty.
        harness.write_bundle_at(
            self.dir / "run-z1",
            shots=harness.sample_shots(3) + [("0004-queue.png", harness.PNG_1PX, "Queue")],
            routes=["Home", "NowPlaying", "Search", "Settings", "Stats", "Queue"],
        )
        harness.build_sample(self.dir / "run-z2")
        b1 = read_bundle(self.dir / "run-z1")
        b2 = read_bundle(self.dir / "run-z2")
        store = DecisionStore("run-z2")
        s = ReviewSession("run-z2", b2, diff_bundles(b1, b2), store, prev_bundle=b1)
        items = s.items(show_unchanged=True)
        # Queue is removed; Home, NowPlaying, Search are unchanged.
        for it in items:
            if it.shot.route != "Queue":
                self.assertFalse(it.changed,
                                 f"{it.shot.route} should not be flagged changed")
        removed = [i for i in items if i.removed]
        self.assertEqual(len(removed), 1)
        self.assertEqual(removed[0].shot.route, "Queue")

    def probe_bundle(self, name, notes):
        root = self.dir / name
        write_bundle(
            root,
            harness.sample_meta(app="Clock", source="probe"),
            shots=[("0001-home.png", harness.PNG_1PX, "Probe"),
                   ("0002-search.png", harness.PNG_1PX, "Probe")],
            keys=[],
            routes=["Probe"],
            logcat=b"x\n",
            notes=notes,
        )
        return root

    def test_a_repeat_probe_shows_its_notes_without_show_unchanged(self):
        """Two probes of one app share the single `Probe` route and often the
        same count and labels, so diff_bundles marks nothing changed; every
        observation must still be reviewable by default or the second probe
        is invisible."""
        root1 = self.probe_bundle("probe-1", {
            "0001-home.png": "first probe: keypad focus ring invisible",
            "0002-search.png": "first probe: typing pauses playback"})
        root2 = self.probe_bundle("probe-2", {
            "0001-home.png": "second probe: back key exits the dialog",
            "0002-search.png": "second probe: results row overlaps the hint"})
        b1, b2 = read_bundle(root1), read_bundle(root2)
        diff = diff_bundles(b1, b2)
        self.assertEqual(diff.attention(), (),
                         "same route, count and labels: the diff moved nothing")
        session = ReviewSession("probe-2", b2, diff, DecisionStore("probe-2"),
                                prev_bundle=b1)
        shown = session.items()
        self.assertEqual(
            [b2.notes[i.shot.name] for i in shown],
            ["second probe: back key exits the dialog",
             "second probe: results row overlaps the hint"],
            "both of the second probe's notes must be in the default list")
        self.assertTrue(all(i.changed for i in shown),
                        "a note-bearing shot is an attention item")

    def test_apply_targets_unchanged_item_when_show_unchanged_is_true(self):
        """apply must pass show_unchanged through to current() — the ruling."""
        root2 = build_session(self.dir, second=True)
        harness.write_bundle_at(
            root2,
            shots=harness.sample_shots(3) + [("0004-queue.png", harness.PNG_1PX, "Queue")],
            routes=["Home", "NowPlaying", "Search", "Settings", "Stats", "Queue"],
        )
        b2 = read_bundle(root2)
        s = ReviewSession("run-2", b2, diff_bundles(self.b1, b2), DecisionStore("run-2"))
        # Queue is changed (added), the rest are unchanged.
        # With show_unchanged=True, ordering is: Queue(0), Home(1), NowPlaying(2), Search(3).
        # Navigate past Queue to Home (an unchanged shot) via the public API.
        s.advance(show_unchanged=True)
        d = s.apply("clean", "", at="t", show_unchanged=True)
        # The decision must land on Home, not on Queue.
        self.assertEqual(d.shot_id, shot_id("run-2", b2.shots[0]))  # Home
        self.assertNotEqual(d.shot_id, shot_id("run-2", b2.shots[3]))  # not Queue
