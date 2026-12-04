import json
import tempfile
import unittest
from pathlib import Path

import harness
import proposals
from proposals import Proposal, Ref, make_id


def a_proposal(**over):
    base = dict(id="R:proposal:abcd1234ef", repo="R", title="Raise contrast",
                argument="The hint text is 2.1:1; the rule is 4.5:1.",
                refs=(Ref("run-1", "0001-home.png"),), source="critique",
                priority="S2", status="open", deny_reason="", task_id="",
                created="2026-10-04T00:00:00Z", updated="2026-10-04T00:00:00Z")
    base.update(over)
    return Proposal(**base)


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._real = proposals.PROPOSALS_DIR
        proposals.PROPOSALS_DIR = self.dir
        self.runs = self.dir / "runs"
        # A complete bundle: validate resolves refs through bundle.read_bundle,
        # so a bare shots directory is no longer enough. The app name matches
        # the repo: a bundle from another app must be refused.
        harness.write_bundle_at(self.runs / "run-1", app="R")

    def tearDown(self):
        proposals.PROPOSALS_DIR = self._real

    def test_round_trip(self):
        p = a_proposal()
        proposals.save("R", [p])
        self.assertEqual(proposals.load("R"), [p])

    def test_absent_repo_is_silent(self):
        self.assertEqual(proposals.load("Nope"), [])

    def test_ids_are_deterministic_and_normalised(self):
        self.assertEqual(make_id("R", "  Raise   Contrast "),
                         make_id("R", "raise contrast"))
        self.assertNotEqual(make_id("R", "raise contrast"),
                            make_id("S", "raise contrast"))

    def test_merge_unions_refs_and_keeps_status(self):
        old = a_proposal(status="denied", deny_reason="not now")
        new = a_proposal(refs=(Ref("run-2", "0003-timers.png"),))
        merged = proposals.merge([old], [new])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].status, "denied")
        self.assertEqual(merged[0].deny_reason, "not now")
        self.assertEqual({(r.run_id, r.shot) for r in merged[0].refs},
                         {("run-1", "0001-home.png"), ("run-2", "0003-timers.png")})

    def test_merge_dedupes_refs_within_one_incoming(self):
        old = a_proposal(refs=(Ref("run-1", "0001-home.png"),))
        new = a_proposal(refs=(Ref("run-2", "0003-timers.png"),
                               Ref("run-2", "0003-timers.png"),
                               Ref("run-1", "0001-home.png")))
        merged = proposals.merge([old], [new])
        self.assertEqual(len(merged), 1)
        self.assertEqual([(r.run_id, r.shot) for r in merged[0].refs],
                         [("run-1", "0001-home.png"),
                          ("run-2", "0003-timers.png")])

    def test_validate_accepts_a_good_proposal(self):
        raw = {"title": "Raise contrast", "argument": "why",
               "refs": [{"run_id": "run-1", "shot": "0001-home.png"}],
               "priority": "S2"}
        p = proposals.validate(raw, "R", self.runs)
        self.assertEqual(p.id, make_id("R", "Raise contrast"))
        self.assertEqual(p.source, "critique")
        self.assertEqual(p.status, "open")
        self.assertTrue(p.created, "a validated proposal carries a created stamp")
        self.assertTrue(p.updated, "a validated proposal carries an updated stamp")

    def test_validate_rejects_a_bundle_from_another_app(self):
        harness.write_bundle_at(self.runs / "run-2", app="R")
        raw = {"title": "t", "argument": "a",
               "refs": [{"run_id": "run-2", "shot": "0001-home.png"}],
               "priority": "S3"}
        # Same app as the bundle: accepted.
        self.assertEqual(proposals.validate(raw, "R", self.runs).repo, "R")
        # Another app citing it: refused, naming both sides.
        with self.assertRaises(ValueError) as ctx:
            proposals.validate(raw, "S", self.runs)
        self.assertIn("'R'", str(ctx.exception))
        self.assertIn("'S'", str(ctx.exception))

    def test_validate_rejects_an_unknown_shot_naming_it(self):
        raw = {"title": "t", "argument": "a",
               "refs": [{"run_id": "run-1", "shot": "9999-nope.png"}],
               "priority": "S3"}
        with self.assertRaises(ValueError) as ctx:
            proposals.validate(raw, "R", self.runs)
        self.assertIn("9999-nope.png", str(ctx.exception))

    def test_validate_rejects_an_unknown_bundle(self):
        raw = {"title": "t", "argument": "a",
               "refs": [{"run_id": "run-9", "shot": "0001-home.png"}],
               "priority": "S3"}
        with self.assertRaises(ValueError) as ctx:
            proposals.validate(raw, "R", self.runs)
        self.assertIn("run-9", str(ctx.exception))

    def test_validate_rejects_traversal_in_run_id(self):
        # A real, valid bundle one level out: without the single-component
        # gate, "../other" would resolve to it and pass. It carries the same
        # app as the repo so only the traversal gate can reject it.
        harness.write_bundle_at(self.dir / "other", app="R")
        raw = {"title": "t", "argument": "a",
               "refs": [{"run_id": "../other", "shot": "0001-home.png"}],
               "priority": "S3"}
        with self.assertRaises(ValueError) as ctx:
            proposals.validate(raw, "R", self.runs)
        self.assertIn("../other", str(ctx.exception))

    def test_validate_rejects_traversal_in_shot(self):
        raw = {"title": "t", "argument": "a",
               "refs": [{"run_id": "run-1", "shot": "../x.png"}],
               "priority": "S3"}
        with self.assertRaises(ValueError) as ctx:
            proposals.validate(raw, "R", self.runs)
        self.assertIn("../x.png", str(ctx.exception))

    def test_validate_rejects_an_absolute_shot(self):
        raw = {"title": "t", "argument": "a",
               "refs": [{"run_id": "run-1", "shot": "/etc/passwd"}],
               "priority": "S3"}
        with self.assertRaises(ValueError) as ctx:
            proposals.validate(raw, "R", self.runs)
        self.assertIn("/etc/passwd", str(ctx.exception))

    def test_validate_rejects_no_refs(self):
        with self.assertRaises(ValueError) as ctx:
            proposals.validate({"title": "t", "argument": "a", "refs": [],
                                "priority": "S3"}, "R", self.runs)
        self.assertIn("ref", str(ctx.exception).lower())

    def test_validate_rejects_a_non_dict_ref(self):
        with self.assertRaises(ValueError) as ctx:
            proposals.validate({"title": "t", "argument": "a",
                                "refs": ["run-1"], "priority": "S3"},
                               "R", self.runs)
        self.assertIn("ref", str(ctx.exception).lower())

    def test_validate_rejects_a_bad_priority(self):
        raw = {"title": "t", "argument": "a",
               "refs": [{"run_id": "run-1", "shot": "0001-home.png"}],
               "priority": "S9"}
        with self.assertRaises(ValueError) as ctx:
            proposals.validate(raw, "R", self.runs)
        self.assertIn("priority", str(ctx.exception).lower())

    def test_validate_turns_a_degenerate_bundle_entry_into_a_named_valueerror(self):
        """A directory entry that is a file must be a ValueError naming the
        bundle, not a raw OSError leaking from the filesystem."""
        (self.runs / "file-run").write_text("not a directory")
        raw = {"title": "t", "argument": "a",
               "refs": [{"run_id": "file-run", "shot": "0001-home.png"}],
               "priority": "S3"}
        with self.assertRaises(ValueError) as ctx:
            proposals.validate(raw, "R", self.runs)
        self.assertIn("file-run", str(ctx.exception))

    def test_mark_updates_one_proposal_and_returns_it(self):
        proposals.save("R", [a_proposal()])
        got = proposals.mark("R", "R:proposal:abcd1234ef", status="approved",
                             task_id="R:proposal:abcd1234ef")
        self.assertEqual(got.status, "approved")
        self.assertEqual(proposals.load("R")[0].status, "approved")

    def test_mark_approval_requires_a_task_id(self):
        proposals.save("R", [a_proposal()])
        with self.assertRaises(ValueError) as ctx:
            proposals.mark("R", "R:proposal:abcd1234ef", status="approved")
        self.assertIn("task_id", str(ctx.exception))
        with self.assertRaises(ValueError):
            proposals.mark("R", "R:proposal:abcd1234ef", status="approved",
                           task_id="   ")
        self.assertEqual(proposals.load("R")[0].status, "open")

    def test_load_names_the_file_on_a_malformed_record(self):
        path = self.dir / "R.json"
        path.write_text(json.dumps([{"id": "x"}]), encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            proposals.load("R")
        self.assertIn(str(path), str(ctx.exception))

    def test_inbox_dir_follows_a_patched_proposals_dir(self):
        self.assertEqual(proposals.inbox_dir(), self.dir / "inbox")


class MaybeParkTest(unittest.TestCase):
    """Vagueness is not worthlessness: confidence no longer parks a
    proposal; the value rules alone decide."""

    def test_a_low_confidence_proposal_stays_open(self):
        p = a_proposal(confidence="low", benefit_tier="medium", effort="M")
        self.assertEqual(proposals.maybe_park(p).status, "open")

    def test_a_low_benefit_proposal_parks(self):
        p = a_proposal(benefit_tier="low", confidence="high", effort="S")
        self.assertEqual(proposals.maybe_park(p).status, "parked-low-value")

    def test_a_large_effort_without_high_benefit_parks(self):
        p = a_proposal(effort="L", benefit_tier="medium", confidence="high")
        self.assertEqual(proposals.maybe_park(p).status, "parked-low-value")


class DecisionIngestTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._real = proposals.PROPOSALS_DIR
        proposals.PROPOSALS_DIR = self.dir
        self.runs = self.dir / "runs"
        from harness import build_sample
        build_sample(self.runs / "run-1", app="R")

    def tearDown(self):
        proposals.PROPOSALS_DIR = self._real

    def decision(self, note="S2 make the hint bar taller", shot_id="run-1:0001"):
        from decisions import make_decision
        return make_decision(shot_id=shot_id, run_id="run-1", app="R",
                             route="Home", kind="feature", note=note,
                             at="2026-10-04T00:00:00Z")

    def test_a_feature_decision_becomes_a_proposal_with_the_real_shot_name(self):
        got = proposals.decisions_to_proposals("R", [self.decision()], self.runs)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].source, "review")
        self.assertEqual(got[0].priority, "S2")
        self.assertEqual(got[0].refs[0].shot, "0001-home.png")

    def test_a_note_without_a_prefix_defaults_to_s3(self):
        got = proposals.decisions_to_proposals(
            "R", [self.decision(note="make it taller")], self.runs)
        self.assertEqual(got[0].priority, "S3")

    def test_priority_prefix_tolerates_case_and_separators(self):
        cases = [("s2 the hint bar is tall", "S2", "the hint bar is tall"),
                 ("S2: make it taller", "S2", "make it taller"),
                 ("S2 - make it taller", "S2", "make it taller"),
                 ("S9 not a priority", "S3", "S9 not a priority")]
        for note, want_priority, want_title in cases:
            got = proposals.decisions_to_proposals(
                "R", [self.decision(note=note)], self.runs)
            self.assertEqual(got[0].priority, want_priority, note)
            self.assertEqual(got[0].title, want_title, note)

    def test_a_decision_with_a_missing_shot_is_skipped(self):
        got = proposals.decisions_to_proposals(
            "R", [self.decision(shot_id="run-1:9999")], self.runs)
        self.assertEqual(got, [])

    def test_a_confirm_decision_is_not_a_proposal(self):
        from decisions import make_decision
        d = make_decision(shot_id="run-1:0001", run_id="run-1", app="R",
                          route="Home", kind="confirm",
                          note="the play button is misaligned",
                          at="2026-10-04T00:00:00Z")
        self.assertEqual(proposals.decisions_to_proposals("R", [d], self.runs), [])

    def test_sync_merges_and_reports_only_new(self):
        d = self.decision()
        self.assertEqual(proposals.sync_from_decisions("R", [d], self.runs), 1)
        self.assertEqual(proposals.sync_from_decisions("R", [d], self.runs), 0)
        self.assertEqual(len(proposals.load("R")), 1)

    def test_sync_counts_two_decisions_sharing_an_id_once(self):
        # The same suggestion flagged on two shots collapses to one id (the
        # spec merges by note), so the batch must report one new proposal and
        # keep both shots as refs.
        a = self.decision(shot_id="run-1:0001")
        b = self.decision(shot_id="run-1:0002",
                          note="S2 make the hint bar taller\nand also wider")
        self.assertEqual(proposals.sync_from_decisions("R", [a, b], self.runs), 1)
        got = proposals.load("R")
        self.assertEqual(len(got), 1)
        self.assertEqual({r.shot for r in got[0].refs},
                         {"0001-home.png", "0002-nowplaying.png"})
