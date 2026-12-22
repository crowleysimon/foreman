"""Unit tests for skeptical critique proposal peer-review (`critique_review.py`)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import appstate
import critique
import critique_review
import proposals
from opencode_client import ServiceError


class _FakeReviewClient:
    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.models_seen = []
        self.permissions_seen = []
        self.interrupted = []
        self._seq = 0
        self.sessions = {}

    def create_session(self, repo_path, title, model=None, permissions=None):
        self._seq += 1
        sid = f"cr_{self._seq}"
        self.models_seen.append(model)
        self.permissions_seen.append(permissions or [])
        self.sessions[sid] = {"messages": [], "err": False}
        return sid

    def prompt(self, sid, text):
        out_path = None
        for line in text.splitlines():
            if line.startswith("Output file:"):
                out_path = Path(line.split(":", 1)[1].strip())
                break
        payload = self.outputs.pop(0) if self.outputs else {"verdicts": []}
        if payload == "__ERROR__":
            self.sessions[sid]["err"] = True
            return
        if out_path is not None and payload is not None:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(payload), encoding="utf-8")
        self.sessions[sid]["messages"].append({"type": "idle", "outcome": "succeeded"})

    def session(self, sid):
        return {"id": sid}

    def messages(self, sid):
        if self.sessions[sid]["err"]:
            raise ServiceError(500, "boom")
        return self.sessions[sid]["messages"]

    def forms(self, sid, ok404=False):
        return []

    def permissions(self, sid, ok404=False):
        return []

    def interrupt(self, sid):
        self.interrupted.append(sid)


class CritiqueReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._root = appstate.FOREMAN_ROOT
        appstate.FOREMAN_ROOT = self.tmp
        self._cdir = critique.CRITIQUE_DIR
        critique.CRITIQUE_DIR = self.tmp / "critiques"
        self._pdir = proposals.PROPOSALS_DIR
        proposals.PROPOSALS_DIR = self.tmp / "proposals"
        self._rdir = critique_review.CRITIQUE_REVIEWS_DIR
        critique_review.CRITIQUE_REVIEWS_DIR = self.tmp / "critique_reviews"
        self.app_path = self.tmp / "Clock"
        self.app_path.mkdir()

    def tearDown(self):
        appstate.FOREMAN_ROOT = self._root
        critique.CRITIQUE_DIR = self._cdir
        proposals.PROPOSALS_DIR = self._pdir
        critique_review.CRITIQUE_REVIEWS_DIR = self._rdir

    def _make_critique(self, cid: str, items: list[dict]) -> critique.Critique:
        c = critique.Critique(
            id=cid, repo="Clock", session_id="s1", status="done",
            note="inbox written", question=None, started="2026-11-27T00:00:00Z",
            bundle="run-1",
        )
        critique.save(c)
        inbox = critique.inbox_path(c)
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.write_text(json.dumps(items), encoding="utf-8")
        return c

    def test_review_inbox_filters_dropped_proposals_and_uses_reviewer_model(self):
        c = self._make_critique("Clock-c1", [
            {"title": "Real bug in TimerScreen", "argument": "verified"},
            {"title": "Already implemented nitpick", "argument": "wrong"},
        ])
        rev_model = {"providerID": "anthropic", "id": "claude-opus-4"}
        client = _FakeReviewClient([{
            "verdicts": [
                {"index": 0, "keep": True, "reason": "Confirmed missing handler"},
                {"index": 1, "keep": False, "reason": "Already implemented"},
            ]
        }])
        rec = critique_review.review_inbox(
            c, self.app_path, client, rev_model, poll_interval_s=0.01,
        )
        self.assertEqual(rec.status, "done")
        self.assertEqual(rec.kept_count, 1)
        self.assertEqual(rec.dropped_count, 1)
        self.assertEqual(client.models_seen, [rev_model])
        self.assertEqual(
            client.permissions_seen,
            [appstate.read_only_permissions(
                self.app_path, extra_dirs=(critique_review.CRITIQUE_REVIEWS_DIR,)
            )],
        )
        self.assertNotIn(appstate.development_permission(), client.permissions_seen[0])
        self.assertIn({"action": "shell", "resource": "*", "effect": "deny"}, client.permissions_seen[0])
        self.assertFalse(
            any(r.get("action") == "shell" and r.get("effect") == "allow" for r in client.permissions_seen[0])
        )
        self.assertFalse(critique_review.needs_review(c.id))

        filtered = json.loads(critique.inbox_path(c).read_text(encoding="utf-8"))
        self.assertEqual([x["title"] for x in filtered], ["Real bug in TimerScreen"])

    def test_review_inbox_failure_leaves_inbox_intact_and_interrupts(self):
        c = self._make_critique("Clock-c2", [{"title": "Keep on infra fail"}])
        client = _FakeReviewClient(["__ERROR__"])
        rec = critique_review.review_inbox(
            c, self.app_path, client, None, poll_interval_s=0.01,
        )
        self.assertEqual(rec.status, "failed")
        self.assertEqual(len(client.interrupted), 1)
        # Raw inbox preserved so ingestion can fall back safely
        kept = json.loads(critique.inbox_path(c).read_text(encoding="utf-8"))
        self.assertEqual(len(kept), 1)

    def test_three_way_verdicts_enforce_effort_and_confidence_guardrails(self):
        from sweepbridge import load_queue
        import state as sweep_state

        old_q = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.tmp / "queues"
        try:
            c = self._make_critique("Clock-c3", [
                {
                    "title": "Fix BootReceiver goAsync",
                    "argument": "Verified bug",
                    "effort": "S", "confidence": "high", "benefit_tier": "high",
                },
                {
                    "title": "Large feature mistakenly marked auto_approve",
                    "argument": "Big feature",
                    "effort": "L", "confidence": "high", "benefit_tier": "high",
                },
                {
                    "title": "Drop nitpick",
                    "argument": "Minor",
                    "effort": "S", "confidence": "low", "benefit_tier": "low",
                },
            ])
            client = _FakeReviewClient([{
                "verdicts": [
                    {"index": 0, "verdict": "auto_approve", "reason": "Verified S-effort bug"},
                    {"index": 1, "verdict": "auto_approve", "reason": "Should be downgraded by effort=L guardrail"},
                    {"index": 2, "verdict": "drop", "reason": "Nitpick"},
                ]
            }])
            rec = critique_review.review_inbox(c, self.app_path, client, None, poll_interval_s=0.01)
            self.assertEqual(rec.status, "done")
            self.assertEqual(rec.kept_count, 2)
            self.assertEqual(rec.dropped_count, 1)
            self.assertEqual(rec.auto_approved_titles, ("Fix BootReceiver goAsync",))

            p1 = proposals.Proposal(
                id=proposals.make_id("Clock", "Fix BootReceiver goAsync"),
                repo="Clock", title="Fix BootReceiver goAsync", argument="Verified bug",
                refs=(), source="critique", priority="S1", status="open",
                benefit="Fixes lost alarms", benefit_tier="high", effort="S", confidence="high",
            )
            p2 = proposals.Proposal(
                id=proposals.make_id("Clock", "Large feature mistakenly marked auto_approve"),
                repo="Clock", title="Large feature mistakenly marked auto_approve",
                argument="Big feature", refs=(), source="critique", priority="S2", status="open",
                benefit="Big feature", benefit_tier="high", effort="L", confidence="high",
            )
            proposals.save("Clock", [p1, p2])
            n = critique_review.apply_auto_approvals("Clock", rec.auto_approved_titles, limit=2)
            self.assertEqual(n, 1)
            after = {p.title: p for p in proposals.load("Clock")}
            self.assertEqual(after["Fix BootReceiver goAsync"].status, "approved")
            self.assertEqual(after["Fix BootReceiver goAsync"].promote_reason, "reviewer:auto-approve")
            self.assertEqual(after["Large feature mistakenly marked auto_approve"].status, "open")
            self.assertEqual(len(load_queue("Clock")), 1)
        finally:
            sweep_state.QUEUE_DIR = old_q

    def test_salvages_valid_output_json_when_session_never_goes_idle(self):
        class _NeverIdleClient(_FakeReviewClient):
            def prompt(self, sid, text):
                super().prompt(sid, text)
                # Strip the idle message so the session appears to linger forever
                self.sessions[sid]["messages"] = []

        c = self._make_critique("Clock-c4", [
            {"title": "Valid bug", "argument": "verified"},
            {"title": "Drop me", "argument": "noise"},
        ])
        client = _NeverIdleClient([{
            "verdicts": [
                {"index": 0, "verdict": "keep", "reason": "real"},
                {"index": 1, "verdict": "drop", "reason": "noise"},
            ]
        }])
        rec = critique_review.review_inbox(
            c, self.app_path, client, None, poll_interval_s=0.01, timeout_s=0.5,
        )
        self.assertEqual(rec.status, "done", rec.note)
        self.assertEqual(rec.kept_count, 1)
        self.assertEqual(rec.dropped_count, 1)
        self.assertEqual(len(client.interrupted), 1)

    def test_reconcile_interrupted_marks_running_reviews_and_gate_spawns_immediately(self):
        critique_review.CRITIQUE_REVIEWS_DIR.mkdir(parents=True, exist_ok=True)
        rec = critique_review.CritiqueReview(
            critique_id="Clock-c5", repo="Clock", status="running",
            started="2026-12-01T00:00:00Z",
        )
        critique_review.save(rec)
        repaired = critique_review.reconcile_interrupted()
        self.assertEqual(repaired, 1)
        after = critique_review.load("Clock-c5")
        self.assertEqual(after.status, "failed")
        self.assertEqual(after.error_kind, "interrupted")
        self.assertEqual(critique_review.review_gate("Clock-c5"), "spawn")

    def test_review_gate_waits_during_backoff_then_spawns_retry_then_fails_open(self):
        from datetime import datetime, timezone
        critique_review.CRITIQUE_REVIEWS_DIR.mkdir(parents=True, exist_ok=True)
        t0 = datetime(2026, 12, 4, 1, 0, 0, tzinfo=timezone.utc)
        critique_review.save(critique_review.CritiqueReview(
            critique_id="Clock-c6", repo="Clock", status="failed",
            attempt=1, error_kind="service_unavailable",
            started="2026-12-04T01:00:00Z", finished="2026-12-04T01:00:00Z",
        ))
        t10 = datetime(2026, 12, 4, 1, 0, 10, tzinfo=timezone.utc)
        t65 = datetime(2026, 12, 4, 1, 1, 5, tzinfo=timezone.utc)
        self.assertEqual(critique_review.review_gate("Clock-c6", now=t10), "wait")
        self.assertEqual(critique_review.review_gate("Clock-c6", now=t65), "spawn")

        critique_review.save(critique_review.CritiqueReview(
            critique_id="Clock-c6", repo="Clock", status="failed",
            attempt=2, error_kind="service_unavailable",
            started="2026-12-04T01:01:05Z", finished="2026-12-04T01:01:10Z",
        ))
        self.assertEqual(critique_review.review_gate("Clock-c6", now=t65), "ingest")

    def test_review_inbox_increments_attempt_on_retry_and_records_error_kind(self):
        c = self._make_critique("Clock-c7", [{"title": "Keep on infra fail"}])
        client = _FakeReviewClient(["__ERROR__", "__ERROR__"])
        r1 = critique_review.review_inbox(c, self.app_path, client, None, poll_interval_s=0.01)
        self.assertEqual(r1.status, "failed")
        self.assertEqual(r1.attempt, 1)
        self.assertTrue(bool(r1.error_kind))
        r2 = critique_review.review_inbox(c, self.app_path, client, None, poll_interval_s=0.01)
        self.assertEqual(r2.status, "failed")
        self.assertEqual(r2.attempt, 2)
        self.assertEqual(critique_review.review_gate(c.id), "ingest")


if __name__ == "__main__":
    unittest.main()
