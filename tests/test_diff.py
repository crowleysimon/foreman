import tempfile
import unittest
from pathlib import Path

import harness
from bundle import read_bundle
from diff import diff_bundles


class DiffTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp())

    def test_first_run_wants_attention_on_everything(self):
        """Review Focus 4: no predecessor means everything is new."""
        cur = harness.build_sample(self.base / "run-1")
        cur = read_bundle(cur)
        d = diff_bundles(None, cur)
        self.assertEqual(len(d.attention()), 3)
        self.assertEqual(len(d.unchanged), 0)
        self.assertEqual(len(d.removed), 0)

    def test_identical_bundles_have_nothing_to_review(self):
        harness.build_sample(self.base / "run-1")
        harness.build_sample(self.base / "run-2")
        d = diff_bundles(
            read_bundle(self.base / "run-1"), read_bundle(self.base / "run-2")
        )
        self.assertEqual(d.attention(), ())
        self.assertEqual(len(d.unchanged), 3)

    def test_pixel_drift_alone_is_not_a_change(self):
        """Review Focus 1: a ticking clock must not force a re-review."""
        harness.build_sample(self.base / "run-1")
        root2 = self.base / "run-2"
        harness.build_sample(root2)
        # Same routes, different image bytes for every shot.
        for p in sorted((root2 / "shots").glob("*.png")):
            p.write_bytes(harness.PNG_1PX + b"\x00")
        d = diff_bundles(read_bundle(self.base / "run-1"), read_bundle(root2))
        self.assertEqual(d.attention(), ())
        self.assertEqual(len(d.unchanged), 3)

    def test_a_new_route_is_added(self):
        harness.build_sample(self.base / "run-1")
        root2 = self.base / "run-2"
        harness.write_bundle_at(
            root2,
            shots=harness.sample_shots(3) + [("0004-queue.png", harness.PNG_1PX, "Queue")],
            routes=["Home", "NowPlaying", "Search", "Settings", "Stats", "Queue"],
        )
        d = diff_bundles(read_bundle(self.base / "run-1"), read_bundle(root2))
        self.assertEqual([s.route for s in d.added], ["Queue"])
        self.assertEqual(len(d.unchanged), 3)

    def test_a_dropped_route_is_removed(self):
        harness.write_bundle_at(
            self.base / "run-1",
            shots=harness.sample_shots(3) + [("0004-queue.png", harness.PNG_1PX, "Queue")],
            routes=["Home", "NowPlaying", "Search", "Settings", "Stats", "Queue"],
        )
        harness.build_sample(self.base / "run-2")
        d = diff_bundles(read_bundle(self.base / "run-1"), read_bundle(self.base / "run-2"))
        self.assertEqual([s.route for s in d.removed], ["Queue"])

    def test_a_route_visited_twice_reports_the_latest_shot(self):
        harness.build_sample(self.base / "run-1")
        root2 = self.base / "run-2"
        harness.write_bundle_at(
            root2,
            shots=harness.sample_shots(3) + [("0004-home.png", harness.PNG_1PX, "Home")],
            routes=["Home", "NowPlaying", "Search", "Settings", "Stats"],
        )
        d = diff_bundles(read_bundle(self.base / "run-1"), read_bundle(root2))
        # Home now has two shots; the route is not new, but it is not cleanly
        # unchanged either -- it must be surfaced as changed.
        self.assertEqual([s.route for s in d.changed], ["Home"])

    def test_attention_is_in_capture_order(self):
        harness.write_bundle_at(
            self.base / "run-1",
            shots=[("0001-a.png", harness.PNG_1PX, "Home")],
            routes=["Home"],
        )
        root2 = self.base / "run-2"
        harness.write_bundle_at(
            root2,
            shots=[
                ("0001-a.png", harness.PNG_1PX, "Home"),
                ("0002-b.png", harness.PNG_1PX, "Search"),
                ("0003-c.png", harness.PNG_1PX, "Stats"),
            ],
            routes=["Home", "Search", "Stats"],
        )
        d = diff_bundles(read_bundle(self.base / "run-1"), read_bundle(root2))
        self.assertEqual([s.index for s in d.attention()], [2, 3])
