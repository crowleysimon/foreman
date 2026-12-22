import tempfile
import threading
import unittest
from pathlib import Path

import appstate
from decisions import (
    DECISION_KINDS,
    Decision,
    DecisionError,
    DecisionStore,
    make_decision,
)


def mk(kind="confirm", note="Playback stays in Buffering for 8s", **over):
    kw = dict(
        shot_id="run-1:0002", run_id="run-1", app="podcasts",
        route="NowPlaying", kind=kind, note=note,
        at="2026-09-30T10:05:00Z",
    )
    kw.update(over)
    return make_decision(**kw)


class MakeDecisionTest(unittest.TestCase):
    def test_all_four_kinds_are_accepted(self):
        for kind in DECISION_KINDS:
            note = "" if kind == "clean" else "something substantive"
            self.assertEqual(mk(kind=kind, note=note).kind, kind)

    def test_unknown_kind_is_rejected(self):
        with self.assertRaises(DecisionError) as ctx:
            mk(kind="maybe")
        self.assertIn("maybe", str(ctx.exception))

    def test_clean_needs_no_note(self):
        self.assertEqual(mk(kind="clean", note="").note, "")


class ReasonRuleTest(unittest.TestCase):
    """Global constraint 2 / Review Focus 3: dismissals carry a real reason."""

    def test_dismiss_without_a_note_is_rejected(self):
        with self.assertRaises(DecisionError) as ctx:
            mk(kind="dismiss", note="")
        self.assertIn("reason", str(ctx.exception).lower())

    def test_dismiss_with_a_trivial_note_is_rejected(self):
        for trivial in ("n/a", "x", ".", "-", "na", "none", "  "):
            with self.assertRaises(DecisionError) as ctx:
                mk(kind="dismiss", note=trivial)
            self.assertIn("reason", str(ctx.exception).lower())

    def test_dismiss_with_a_real_reason_is_stored(self):
        d = mk(kind="dismiss", note="The hint bar is correct at 200dp; the earlier claim measured the wrong density.")
        self.assertEqual(d.kind, "dismiss")
        self.assertTrue(d.note.startswith("The hint bar"))

    def test_confirm_requires_a_substantive_note_too(self):
        with self.assertRaises(DecisionError):
            mk(kind="confirm", note="x")

    def test_feature_requires_a_substantive_note_too(self):
        with self.assertRaises(DecisionError):
            mk(kind="feature", note="n/a")

    def test_notes_shorter_than_twelve_characters_are_trivial(self):
        with self.assertRaises(DecisionError):
            mk(kind="dismiss", note="too short")


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._orig_decisions_dir = appstate.DECISIONS_DIR
        appstate.DECISIONS_DIR = self.dir  # retarget, as sweep's tests do

    def tearDown(self):
        appstate.DECISIONS_DIR = self._orig_decisions_dir

    def test_put_then_all_round_trips(self):
        s = DecisionStore("run-1")
        s.put(mk())
        s.put(mk(shot_id="run-1:0001", route="Home", kind="clean", note=""))
        got = s.all()
        self.assertEqual(len(got), 2)
        self.assertEqual({g.kind for g in got}, {"confirm", "clean"})

    def test_for_shot_returns_the_decision(self):
        s = DecisionStore("run-1")
        s.put(mk())
        self.assertEqual(s.for_shot("run-1:0002").kind, "confirm")
        self.assertIsNone(s.for_shot("run-1:0009"))

    def test_re_deciding_replaces_rather_than_duplicates(self):
        s = DecisionStore("run-1")
        s.put(mk())
        s.put(mk(note="A different and better description of the same defect."))
        got = s.all()
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0].note.startswith("A different"))

    def test_decisions_are_separate_per_run(self):
        DecisionStore("run-1").put(mk())
        self.assertEqual(DecisionStore("run-2").all(), [])

    def test_confirm_and_feature_are_never_mixed_into_one_list(self):
        """Global constraint 6: bugs and proposals do not share a collection."""
        s = DecisionStore("run-1")
        s.put(mk(kind="confirm", note="Playback stays in Buffering for 8s."))
        s.put(mk(shot_id="run-1:0001", kind="feature", note="Long-press should offer a queue option."))
        self.assertEqual([d.kind for d in s.bugs()], ["confirm"])
        self.assertEqual([d.kind for d in s.proposals()], ["feature"])

    def test_a_truncated_store_never_reads_as_empty(self):
        s = DecisionStore("run-1")
        s.put(mk())
        path = self.dir / "run-1.json"
        path.write_text(path.read_text()[:-3], encoding="utf-8")
        with self.assertRaises(ValueError):
            DecisionStore("run-1").all()

    def test_concurrent_put_preserves_all_decisions(self):
        store = DecisionStore("run-concurrent")
        threads = []
        errors = []
        n_threads = 4
        per_thread = 15

        def worker(tid):
            try:
                for i in range(per_thread):
                    store.put(mk(
                        shot_id=f"run-concurrent:{tid:02d}-{i:03d}",
                        run_id="run-concurrent",
                        note=f"Confirmed defect for worker {tid} item {i}",
                    ))
            except BaseException as exc:
                errors.append(exc)

        for tid in range(n_threads):
            t = threading.Thread(target=worker, args=(tid,))
            threads.append(t)
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        got = store.all()
        self.assertEqual(len(got), n_threads * per_thread)
