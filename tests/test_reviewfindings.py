import tempfile
import unittest
from pathlib import Path

import appstate
from decisions import make_decision
from reviewfindings import (
    DEFAULT_SEVERITY,
    REVIEW_RULE,
    REVIEW_SECTION,
    Citation,
    evidence_from_citation,
    findings_from_confirmations,
    normalise,
    review_finding_id,
    save_review_findings,
)


def confirm(note, shot_id="run-1:0001", route="Home", run_id="run-1"):
    return make_decision(
        shot_id=shot_id, run_id=run_id, app="Clock", route=route,
        kind="confirm", note=note, at="2026-09-30T10:00:00Z",
    )


class NormaliseTest(unittest.TestCase):
    def test_collapses_whitespace_and_case(self):
        self.assertEqual(normalise("Hint bar  overlaps the\nNAV bar"),
                         "hint bar overlaps the nav bar")

    def test_two_wordings_of_one_bug_normalise_alike(self):
        a = normalise("Hint bar overlaps the nav bar")
        b = normalise("hint bar overlaps  the nav bar")
        self.assertEqual(a, b)


class FindingIdTest(unittest.TestCase):
    def test_is_deterministic(self):
        self.assertEqual(
            review_finding_id("Clock", "Hint bar overlaps the nav bar"),
            review_finding_id("Clock", "hint bar  overlaps the NAV bar"),
        )

    def test_differs_per_repo_and_per_summary(self):
        base = review_finding_id("Clock", "hint bar overlaps the nav bar")
        self.assertNotEqual(base, review_finding_id("rss", "hint bar overlaps the nav bar"))
        self.assertNotEqual(base, review_finding_id("Clock", "timer entry accepts empty"))

    def test_review_findings_do_not_all_share_one_id(self):
        """Review Focus 3."""
        a = review_finding_id("Clock", "hint bar overlaps the nav bar")
        b = review_finding_id("Clock", "timer entry accepts empty")
        self.assertNotEqual(a, b)
        self.assertTrue(a.startswith("Clock:review:"))
        self.assertTrue(b.startswith("Clock:review:"))


class FromConfirmationsTest(unittest.TestCase):
    def test_two_screens_one_bug_yields_one_finding(self):
        """Review Focus 2 — the headline case."""
        confirms = [
            confirm("Hint bar overlaps the nav bar", shot_id="run-1:0001", route="Home"),
            confirm("hint bar overlaps  the nav bar", shot_id="run-1:0007", route="Settings"),
        ]
        findings, links = findings_from_confirmations("Clock", confirms)
        self.assertEqual(len(findings), 1)
        self.assertEqual(len(findings[0].evidence), 2)
        self.assertEqual(links["run-1:0001"], links["run-1:0007"])

    def test_each_citation_survives(self):
        confirms = [
            confirm("Hint bar overlaps the nav bar", shot_id="run-1:0001", route="Home"),
            confirm("hint bar overlaps the nav bar", shot_id="run-1:0007", route="Settings"),
        ]
        findings, _ = findings_from_confirmations("Clock", confirms)
        refs = {e.ref for e in findings[0].evidence}
        self.assertEqual(refs, {"run-1:0001", "run-1:0007"})
        self.assertTrue(all(isinstance(e.kind, str) and e.kind for e in findings[0].evidence))

    def test_distinct_bugs_stay_distinct(self):
        confirms = [
            confirm("Hint bar overlaps the nav bar", shot_id="run-1:0001"),
            confirm("Timer entry accepts an empty value", shot_id="run-1:0002"),
        ]
        findings, _ = findings_from_confirmations("Clock", confirms)
        self.assertEqual(len(findings), 2)

    def test_uses_the_review_sentinel_not_a_guideline_rule(self):
        findings, _ = findings_from_confirmations(
            "Clock", [confirm("Hint bar overlaps the nav bar")]
        )
        self.assertEqual(findings[0].rule_id, REVIEW_RULE)
        self.assertEqual(findings[0].section, REVIEW_SECTION)
        self.assertEqual(findings[0].severity, DEFAULT_SEVERITY)

    def test_citation_carries_run_route_and_note(self):
        findings, _ = findings_from_confirmations(
            "Clock", [confirm("Hint bar overlaps the nav bar", shot_id="run-1:0004", route="Timer")]
        )
        e = findings[0].evidence[0]
        self.assertEqual(e.ref, "run-1:0004")
        self.assertTrue(e.ref.startswith("run-1"))
        self.assertIn("Timer", e.excerpt)
        self.assertIn("Hint bar", e.excerpt)

    def test_citation_fields_survive_into_evidence(self):
        """Citation is the internal shape; Evidence is what leaves the module."""
        c = Citation(run_id="run-1", shot_id="run-1:0004", route="Timer",
                     note="Hint bar overlaps the nav bar")
        e = evidence_from_citation(c)
        self.assertEqual(e.kind, "shot")
        self.assertEqual(e.ref, c.shot_id)           # shot_id
        self.assertTrue(e.ref.startswith(c.run_id))  # run_id, as shot_id's prefix
        self.assertIn(c.route, e.excerpt)            # route
        self.assertIn(c.note, e.excerpt)             # note

    def test_non_confirm_decisions_are_ignored(self):
        d = make_decision(
            shot_id="run-1:0001", run_id="run-1", app="Clock", route="Home",
            kind="clean", note="", at="2026-09-30T10:00:00Z",
        )
        findings, links = findings_from_confirmations("Clock", [d])
        self.assertEqual(findings, [])
        self.assertEqual(links, {})

    def test_feature_decisions_are_ignored(self):
        """Global constraint 1: proposals never enter the bug queue."""
        d = make_decision(
            shot_id="run-1:0001", run_id="run-1", app="Clock", route="Home",
            kind="feature", note="Long-press should offer a queue option.",
            at="2026-09-30T10:00:00Z",
        )
        findings, links = findings_from_confirmations("Clock", [d])
        self.assertEqual(findings, [])
        self.assertEqual(links, {})


class SaveTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "findings.json"

    def test_round_trips_through_sweeps_own_format(self):
        confirms = [
            confirm("Hint bar overlaps the nav bar", shot_id="run-1:0001"),
            confirm("hint bar overlaps  the nav bar", shot_id="run-1:0007"),
        ]
        findings, _ = findings_from_confirmations("Clock", confirms)
        save_review_findings("Clock", findings, self.path)
        import json
        raw = json.loads(self.path.read_text())
        self.assertEqual(len(raw), 1)
        self.assertEqual(raw[0]["rule_id"], REVIEW_RULE)
        self.assertEqual(len(raw[0]["evidence"]), 2)

    def test_saving_merges_with_findings_already_on_disk(self):
        save_review_findings("Clock", findings_from_confirmations(
            "Clock", [confirm("Hint bar overlaps the nav bar", shot_id="run-1:0001")]
        )[0], self.path)
        save_review_findings("Clock", findings_from_confirmations(
            "Clock", [confirm("Hint bar overlaps the nav bar", shot_id="run-2:0003")]
        )[0], self.path)
        import json
        raw = json.loads(self.path.read_text())
        self.assertEqual(len(raw), 1)
        self.assertEqual(len(raw[0]["evidence"]), 2)
        self.assertEqual({e["ref"] for e in raw[0]["evidence"]},
                         {"run-1:0001", "run-2:0003"})

    def test_saving_a_finding_for_the_wrong_repo_raises(self):
        findings, _ = findings_from_confirmations(
            "rss", [confirm("Hint bar overlaps the nav bar")]
        )
        with self.assertRaises(ValueError) as cm:
            save_review_findings("Clock", findings, self.path)
        message = str(cm.exception)
        self.assertIn("rss", message)
        self.assertIn("Clock", message)
        self.assertFalse(self.path.exists())
