"""Tests for patterns.py — cross-app propagation, denial learning, and retire."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import patterns
import proposals


class PatternsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._pdir = patterns.PATTERNS_DIR
        patterns.PATTERNS_DIR = self.tmp / "patterns"
        self._prop = proposals.PROPOSALS_DIR
        proposals.PROPOSALS_DIR = self.tmp / "proposals"

    def tearDown(self):
        patterns.PATTERNS_DIR = self._pdir
        proposals.PROPOSALS_DIR = self._prop

    def test_roundtrip_and_derive_key(self):
        key = patterns.derive_key("s4-hintbar-pin", "Pin HintBar to bottom")
        self.assertEqual(key, "s4-hintbar-pin")
        slug = patterns.derive_key("", "Pin HintBar to Bottom!")
        self.assertEqual(slug, "pin-hintbar-to-bottom")

        pat = patterns.Pattern(
            key=key,
            title="Pin HintBar to bottom",
            why="HintBar drifted on short screens",
            suggested_change="Use FamilyScaffold bottomBar slot",
            contract_clause="s4-hintbar-pin",
            source_app="Clock",
            source_commit="abc1234",
            first_seen="2026-11-26T18:00:00Z",
        )
        patterns.save(pat)
        self.assertEqual(patterns.load(key), pat)
        self.assertEqual(patterns.list_patterns(), [key])

    def test_propagate_creates_deduped_proposals_and_respects_denials_and_retire(self):
        pat = patterns.Pattern(
            key="s4-hintbar-pin",
            title="Pin HintBar to bottom",
            why="HintBar drifted",
            suggested_change="Use FamilyScaffold bottomBar",
            contract_clause="s4-hintbar-pin",
            source_app="Clock",
            source_commit="abc1234",
            first_seen="2026-11-26T18:00:00Z",
        )
        patterns.save(pat)

        siblings = ("Clock", "Notes", "Weather")
        created = patterns.propagate(pat, siblings)
        self.assertEqual(sorted(created), ["Notes", "Weather"])
        self.assertEqual(proposals.load("Clock"), [])
        notes_props = proposals.load("Notes")
        self.assertEqual(len(notes_props), 1)
        self.assertEqual(notes_props[0].source, "propagation")
        self.assertEqual(notes_props[0].promote_reason, "pattern:s4-hintbar-pin")

        # Re-propagating does not duplicate existing proposals
        created_again = patterns.propagate(pat, siblings)
        self.assertEqual(created_again, [])
        self.assertEqual(len(proposals.load("Notes")), 1)

        # Deny Notes -> Notes is never re-proposed even if its proposal file is cleared
        p_after = patterns.deny("s4-hintbar-pin", "Notes", "custom layout", total_siblings=2)
        self.assertFalse(p_after.retired)
        proposals.save("Notes", [])
        self.assertEqual(patterns.propagate(p_after, siblings), [])

        # Re-propose clears denial
        p_re = patterns.clear_denial("s4-hintbar-pin", "Notes")
        self.assertNotIn("Notes", p_re.denials)
        self.assertEqual(patterns.propagate(p_re, siblings), ["Notes"])

        # Deny both siblings -> auto-retires pattern
        patterns.deny("s4-hintbar-pin", "Notes", "no", total_siblings=2)
        p_ret = patterns.deny("s4-hintbar-pin", "Weather", "no", total_siblings=2)
        self.assertTrue(p_ret.retired)
        proposals.save("Weather", [])
        self.assertEqual(patterns.propagate(p_ret, siblings), [])

    def test_manual_retire_stops_propagation(self):
        pat = patterns.Pattern(
            key="s5-wrap-list",
            title="Wrap list focus",
            why="D-pad wrap",
            suggested_change="Wrap at ends",
            contract_clause="s5-wrap-list",
            source_app="Clock",
            source_commit="def5678",
            first_seen="2026-11-26T18:00:00Z",
        )
        patterns.save(pat)
        ret = patterns.retire("s5-wrap-list")
        self.assertTrue(ret.retired)
        self.assertEqual(patterns.propagate(ret, ("Clock", "Notes")), [])

    def test_long_app_specific_paragraph_uses_clean_clause_title_and_low_confidence(self):
        long_summary = (
            "The entire Compose UI is exemplary for this rule: 275 stringResource() call sites, "
            "a ~190-entry strings.xml with correct plurals. The violation is isolated to "
            "PodcastLibrary.kt and LibrarySessionCallback.kt."
        )
        pat = patterns.Pattern(
            key="s5-string-resources",
            title=long_summary,
            why=long_summary,
            suggested_change=long_summary,
            contract_clause="s5-string-resources",
            source_app="podcasts",
            source_commit="e13a22b",
            first_seen="2026-12-04T04:31:21Z",
        )
        patterns.save(pat)
        created = patterns.propagate(pat, ("podcasts", "Clock"))
        self.assertEqual(created, ["Clock"])
        props = proposals.load("Clock")
        self.assertEqual(len(props), 1)
        self.assertEqual(props[0].title, "Check s5-string-resources (propagated from podcasts)")
        self.assertEqual(props[0].confidence, "low")
        self.assertEqual(props[0].benefit_tier, "medium")
        self.assertEqual(props[0].effort, "M")


if __name__ == "__main__":
    unittest.main()
