import json
import tempfile
import unittest
from pathlib import Path

import appstate
import install
from tests.test_checker import _write_bundle

import autoland_review
import fieldnotes


class _ReviewFakeClient:
    def __init__(self, payloads: list[str | None]):
        self.payloads = list(payloads)
        self.sessions: dict[str, dict] = {}
        self.calls = 0

    def create_session(self, repo_path, title, model=None, permissions=None):
        self.calls += 1
        sid = f"rev_{self.calls}"
        self.sessions[sid] = {"messages": [], "prompts": []}
        return sid

    def prompt(self, sid, text):
        s = self.sessions[sid]
        s["prompts"].append(text)
        s["messages"].append({"type": "user", "text": text})
        # Extract output path from prompt
        out_path = None
        for line in text.splitlines():
            if line.strip().startswith("Output file:"):
                out_path = Path(line.split("Output file:", 1)[1].strip())
                break
        raw = self.payloads.pop(0) if self.payloads else None
        if raw is not None and out_path is not None:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(raw, encoding="utf-8")
        s["messages"].append({"type": "idle", "outcome": "succeeded"})

    def messages(self, sid):
        return self.sessions[sid]["messages"]

    def forms(self, sid, ok404=False):
        return []

    def permissions(self, sid, ok404=False):
        return []

    def interrupt(self, sid):
        pass


class FieldNotesAndReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._orig_fn_dir = fieldnotes.FIELD_NOTES_DIR
        self._orig_inst_dir = install.INSTALLS_DIR
        self._orig_rev_dir = autoland_review.REVIEWS_DIR
        fieldnotes.FIELD_NOTES_DIR = self.tmp / "field_notes"
        install.INSTALLS_DIR = self.tmp / "installs"
        autoland_review.REVIEWS_DIR = self.tmp / "reviews"

    def tearDown(self):
        fieldnotes.FIELD_NOTES_DIR = self._orig_fn_dir
        install.INSTALLS_DIR = self._orig_inst_dir
        autoland_review.REVIEWS_DIR = self._orig_rev_dir

    def test_field_note_roundtrip_and_sync_watermark_with_done_working_installs(self):
        n_clock = fieldnotes.FieldNote(
            id="Clock-1",
            repo="Clock",
            base="main",
            pre_sha="1111111",
            post_sha="2222222",
            commits=({"sha": "2222222", "subject": "fix: timer alarm", "when": "2026-11-26T10:00:00Z"},),
            headline="Timer alarm focus fix",
            what_changed="Restores focus after dismissing alarm.",
            look_for_on_device=("Dismiss an alarm and move D-pad",),
            decisions=(),
            bundle_id="autoland-Clock-1",
            landed_at="2026-11-26T10:00:00Z",
        )
        n_weather = fieldnotes.FieldNote(
            id="Weather-1",
            repo="Weather",
            base="main",
            pre_sha="aaaaaaa",
            post_sha="bbbbbbb",
            commits=({"sha": "bbbbbbb", "subject": "feat: radar zoom", "when": "2026-11-26T10:05:00Z"},),
            headline="Radar zoom hint",
            what_changed="Shows radar zoom hint.",
            look_for_on_device=("Open Radar and press Up/Down",),
            decisions=(),
            bundle_id="autoland-Weather-1",
            landed_at="2026-11-26T10:05:00Z",
        )
        fieldnotes.save(n_clock)
        fieldnotes.save(n_weather)
        self.assertEqual(fieldnotes.load("Clock-1"), n_clock)

        unsynced, history = fieldnotes.partition_notes()
        self.assertEqual([n.id for n in unsynced], ["Weather-1", "Clock-1"])
        self.assertEqual(history, [])

        # Simulate Done working where Weather failed -> install.done_working sets job.status="failed",
        # yet Clock's own install-release entry succeeded and must still sync Clock's FieldNote!
        job = install.Job(
            id="install.1",
            status="failed",
            phase="install",
            note="Weather failed",
            total=2,
            entries=(
                install.Entry(app="Clock", pkg="com.crowleysimon.clock", action="install-release", result="ok", note=""),
                install.Entry(app="Weather", pkg="com.crowleysimon.weather", action="install-release", result="failed", note="err"),
            ),
            started="2026-11-26T10:01:00Z",
            finished="2026-11-26T10:02:00Z",
        )
        install.save(job)

        unsynced2, history2 = fieldnotes.partition_notes()
        self.assertEqual([n.id for n in unsynced2], ["Weather-1"])
        self.assertEqual([n.id for n in history2], ["Clock-1"])

        # Manual Mark synced on Weather advances watermark
        fieldnotes.mark_synced("Weather", at="2026-11-26T10:10:00Z")
        unsynced3, history3 = fieldnotes.partition_notes()
        self.assertEqual(unsynced3, [])
        self.assertEqual(len(history3), 2)

        # Truncated >24k diffs still list all changed files up front
        huge_diff = (
            "diff --git a/First.kt b/First.kt\n+" + ("a" * 25_000) + "\n"
            "diff --git a/TailFile.kt b/TailFile.kt\n+val tail = 1\n"
        )
        brief = autoland_review.review_brief(
            "Clock",
            self.tmp,
            self.tmp / "out.json",
            diff_text=huge_diff,
            commits=[{"sha": "111", "subject": "feat"}],
            task_specs=["Spec"],
            bundle_root=_write_bundle(self.tmp / "b_trunc"),
            check_summary="ok",
        )
        self.assertIn("TailFile.kt", brief)
        self.assertIn("Tier 2 (`testDebugUnitTest` and `lintDebug`) has", brief)

    def test_review_blocker_overrides_pass_and_empty_checks_fallback_to_subjects(self):
        b = _write_bundle(self.tmp / "bundle1")
        contradictory = json.dumps({
            "verdict": "pass",
            "issues": [{"severity": "blocker", "file": "Timer.kt", "summary": "Missing null check"}],
            "significance_reason": "",
            "field_note": {"headline": "Timer", "what_changed": "Changed.", "look_for_on_device": ["Check timer"]},
        })
        out_fail = autoland_review.run_review(
            "Clock-L1",
            "Clock",
            self.tmp,
            _ReviewFakeClient([contradictory]),
            None,
            diff_text="diff --git a/Timer.kt b/Timer.kt\n+val x = 1\n",
            commits=[{"sha": "1234567", "subject": "fix: timer"}],
            task_specs=["Fix timer"],
            bundle_root=b,
            check_summary="1 screen checked, 0 findings",
            poll_interval_s=0.01,
        )
        self.assertEqual(out_fail.status, "fail")
        self.assertEqual(len(out_fail.issues), 1)

        empty_checks = json.dumps({
            "verdict": "pass",
            "issues": [{"severity": "minor", "file": "Timer.kt", "summary": "Nit"}],
            "significance_reason": "",
            "field_note": {"headline": "Fixed timer", "what_changed": "Fixes timer.", "look_for_on_device": []},
        })
        out_pass = autoland_review.run_review(
            "Clock-L2",
            "Clock",
            self.tmp,
            _ReviewFakeClient([empty_checks]),
            None,
            diff_text="diff --git a/Timer.kt b/Timer.kt\n+val x = 1\n",
            commits=[{"sha": "1234567", "subject": "fix: timer reset"}],
            task_specs=["Fix timer"],
            bundle_root=b,
            check_summary="1 screen checked, 0 findings",
            poll_interval_s=0.01,
        )
        self.assertEqual(out_pass.status, "pass")
        self.assertEqual(out_pass.look_for_on_device, ("fix: timer reset",))

    def test_review_handles_significant_and_approve_significant_override(self):
        b = _write_bundle(self.tmp / "bundle2")
        sig_json = json.dumps({
            "verdict": "significant",
            "issues": [],
            "significance_reason": "Drops stopwatch lap list",
            "field_note": {"headline": "Stopwatch", "what_changed": "Updated.", "look_for_on_device": ["Open stopwatch"]},
        })
        out_hold = autoland_review.run_review(
            "Clock-L3",
            "Clock",
            self.tmp,
            _ReviewFakeClient([sig_json]),
            None,
            diff_text="diff",
            commits=[{"sha": "1234567", "subject": "feat: stopwatch"}],
            task_specs=["Update stopwatch"],
            bundle_root=b,
            check_summary="ok",
            approve_significant=False,
            poll_interval_s=0.01,
        )
        self.assertEqual(out_hold.status, "significant")
        self.assertIn("lap list", out_hold.significance_reason)

        out_approved = autoland_review.run_review(
            "Clock-L4",
            "Clock",
            self.tmp,
            _ReviewFakeClient([sig_json]),
            None,
            diff_text="diff",
            commits=[{"sha": "1234567", "subject": "feat: stopwatch"}],
            task_specs=["Update stopwatch"],
            bundle_root=b,
            check_summary="ok",
            approve_significant=True,
            poll_interval_s=0.01,
        )
        self.assertEqual(out_approved.status, "pass")

    def test_review_retries_corrupt_json_once_then_marks_infra_failed(self):
        b = _write_bundle(self.tmp / "bundle3")
        good_json = json.dumps({
            "verdict": "pass",
            "issues": [],
            "significance_reason": "",
            "field_note": {"headline": "Ok", "what_changed": "Ok.", "look_for_on_device": ["Check home"]},
        })
        c1 = _ReviewFakeClient(["{not valid json", good_json])
        out_retry = autoland_review.run_review(
            "Clock-L5",
            "Clock",
            self.tmp,
            c1,
            None,
            diff_text="diff",
            commits=[{"sha": "111", "subject": "fix"}],
            task_specs=[],
            bundle_root=b,
            check_summary="ok",
            poll_interval_s=0.01,
        )
        self.assertEqual(out_retry.status, "pass")
        self.assertEqual(c1.calls, 2)

        c2 = _ReviewFakeClient([None, "{bad"])
        out_infra = autoland_review.run_review(
            "Clock-L6",
            "Clock",
            self.tmp,
            c2,
            None,
            diff_text="diff",
            commits=[{"sha": "111", "subject": "fix"}],
            task_specs=[],
            bundle_root=b,
            check_summary="ok",
            poll_interval_s=0.01,
        )
        self.assertEqual(out_infra.status, "infra_failed")
        self.assertEqual(c2.calls, 2)

    def test_review_sends_wrapup_nudge_before_timeout_and_accepts_verdict(self):
        b = _write_bundle(self.tmp / "bundle_nudge")
        good_json = json.dumps({
            "verdict": "pass",
            "issues": [],
            "significance_reason": "",
            "field_note": {
                "headline": "Wrapped up on nudge",
                "what_changed": "Done.",
                "look_for_on_device": ["Check home"],
            },
        })

        class _SlowThenNudgedClient:
            def __init__(self):
                self.prompts = []
                self.out_path = None
                self.done = False

            def create_session(self, cwd, title, model=None, permissions=None):
                return "ses_slow"

            def prompt(self, sid, text):
                self.prompts.append(text)
                if len(self.prompts) == 1:
                    for ln in text.splitlines():
                        if ln.startswith("Output file: "):
                            self.out_path = Path(ln.split(": ", 1)[1].strip())
                            break
                elif "Time budget nearly reached" in text and self.out_path is not None:
                    self.out_path.write_text(good_json, encoding="utf-8")
                    self.done = True

            def forms(self, sid, ok404=False):
                return []

            def permissions(self, sid, ok404=False):
                return []

            def messages(self, sid):
                if self.done:
                    return [{"info": {"role": "assistant", "finish": "stop"}, "parts": []}]
                return [{"info": {"role": "assistant"}, "parts": []}]

            def interrupt(self, sid):
                pass

        c = _SlowThenNudgedClient()
        out = autoland_review.run_review(
            "Browser-Nudge",
            "Browser",
            self.tmp,
            c,
            None,
            diff_text="diff --git a/A.kt b/A.kt\n+val x = 1\n",
            commits=[{"sha": "111", "subject": "feat"}],
            task_specs=[],
            bundle_root=b,
            check_summary="ok",
            poll_interval_s=0.01,
            timeout_s=0.15,
        )
        self.assertEqual(out.status, "pass")
        self.assertEqual(out.headline, "Wrapped up on nudge")
        self.assertEqual(len(c.prompts), 2)
        self.assertIn("Time budget nearly reached", c.prompts[1])
        self.assertIn("(+1/-0)", autoland_review._truncate_diff(
            "diff --git a/A.kt b/A.kt\n+" + ("x" * 25_000) + "\n"
        ))


if __name__ == "__main__":
    unittest.main()
