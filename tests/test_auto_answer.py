"""Tests for auto_answer.py — two-agent peer-reviewed question auto-resolver."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import appstate
import auto_answer
import dispatch
import usage
from opencode_client import ServiceError


class _FakeClient:
    """In-memory OpenCode fake driving Proposer + Verifier + parked session."""

    def __init__(self, *, forms=None, messages=None, agent_outputs=None, transient_404=False):
        self.live_forms = list(forms if forms is not None else [])
        self.live_messages = list(messages if messages is not None else [])
        self.agent_outputs = list(agent_outputs if agent_outputs is not None else [])
        self.transient_404 = transient_404
        self._seq = 0
        self._msg_calls: dict[str, int] = {}
        self.sessions: dict[str, dict] = {}
        self.replies: list[tuple[str, str, dict]] = []
        self.interrupted: list[str] = []

    def create_session(self, repo_path, title, model=None, permissions=None):
        self._seq += 1
        sid = f"aa_ses_{self._seq}"
        self.sessions[sid] = {
            "title": title,
            "prompts": [],
            "messages": [],
            "permissions": permissions or [],
        }
        return sid

    def prompt(self, sid, text):
        self.sessions[sid]["prompts"].append(text)
        out_path = None
        for line in text.splitlines():
            if line.startswith("Output file:"):
                out_path = Path(line.split(":", 1)[1].strip())
                break
        if self.agent_outputs:
            payload = self.agent_outputs.pop(0)
            if payload == "__TIMEOUT__":
                return
            if payload == "__ERROR__":
                self.sessions[sid]["fail_error"] = True
                return
            if payload is not None and out_path is not None:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(
                    payload if isinstance(payload, str) else json.dumps(payload),
                    encoding="utf-8",
                )
        self.sessions[sid]["messages"].append({"type": "idle", "outcome": "succeeded"})

    def session(self, sid):
        return {"id": sid}

    def messages(self, sid):
        if sid in self.sessions:
            if self.sessions[sid].get("fail_error"):
                raise ServiceError(500, "boom")
            self._msg_calls[sid] = self._msg_calls.get(sid, 0) + 1
            if self.transient_404 and self._msg_calls[sid] == 1:
                raise ServiceError(404, "transient 404")
            return self.sessions[sid]["messages"]
        return self.live_messages

    def forms(self, sid, ok404=False):
        if sid in self.sessions:
            return []
        return list(self.live_forms)

    def permissions(self, sid, ok404=False):
        return []

    def reply_form(self, sid, form_id, answer):
        self.replies.append((sid, form_id, answer))
        self.live_forms = [f for f in self.live_forms if str(f.get("id", "")) != form_id]

    def interrupt(self, sid):
        self.interrupted.append(sid)


class AutoAnswerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.repo_path = self.tmp / "Clock"
        self.repo_path.mkdir()
        self._dir = auto_answer.AUTO_ANSWERS_DIR
        auto_answer.AUTO_ANSWERS_DIR = self.tmp / "auto_answers"
        self.sample_form = {
            "id": "form_1",
            "title": "Where should the helper live?",
            "fields": [
                {
                    "key": "location",
                    "title": "File location",
                    "options": [
                        {"value": "same_file", "label": "Same file"},
                        {"value": "new_util", "label": "New util file"},
                    ],
                }
            ],
        }

    def tearDown(self):
        auto_answer.AUTO_ANSWERS_DIR = self._dir

    def test_stale_form_id_timeout_reject_corrupt_retry_and_unexpected_error(self):
        # 1. Initial stale form_id -> failed without spawning agents
        c_stale = _FakeClient(forms=[self.sample_form])
        rec_stale = auto_answer.resolve_question(
            repo="Clock", repo_path=self.repo_path, source_kind="batch", source_id="b1",
            task_id="Clock:t1", lineage_id="", session_id="ses_s1", form_id="wrong_id",
            client=c_stale, model=None, poll_interval_s=0.01,
        )
        self.assertEqual(rec_stale.status, "failed")
        self.assertEqual(len(c_stale.sessions), 0)

        # 2. Pre-reply_form TOCTOU: form disappears while verifier runs -> failed, no reply_form
        class _VanishingClient(_FakeClient):
            def __init__(self, **kw):
                super().__init__(**kw)
                self._form_reads = 0

            def forms(self, sid, ok404=False):
                if sid in self.sessions:
                    return []
                self._form_reads += 1
                return list(self.live_forms) if self._form_reads == 1 else []

        c_toctou = _VanishingClient(
            forms=[self.sample_form],
            agent_outputs=[
                {"significance": "routine", "answer": {"location": "same_file"}, "reasoning": "ok", "summary": "ok"},
                {"verdict": "approve", "reason": "ok", "summary": "ok"},
            ],
        )
        rec_toctou = auto_answer.resolve_question(
            repo="Clock", repo_path=self.repo_path, source_kind="batch", source_id="b1",
            task_id="Clock:t1", lineage_id="", session_id="ses_s2", form_id="form_1",
            client=c_toctou, model=None, poll_interval_s=0.01,
        )
        self.assertEqual(rec_toctou.status, "failed")
        self.assertEqual(c_toctou.replies, [])

        # 3. Timeout interrupts agent and escalates
        c_to = _FakeClient(forms=[self.sample_form], agent_outputs=["__TIMEOUT__"])
        rec_to = auto_answer.resolve_question(
            repo="Clock", repo_path=self.repo_path, source_kind="batch", source_id="b1",
            task_id="Clock:t1", lineage_id="", session_id="ses_s3", form_id="form_1",
            client=c_to, model=None, poll_interval_s=0.01, timeout_s=0.03,
        )
        self.assertEqual(rec_to.status, "escalated")
        self.assertEqual(len(c_to.interrupted), 1)

        # 4. Verifier "reject" escalates without replying
        c_rej = _FakeClient(
            forms=[self.sample_form],
            agent_outputs=[
                {"significance": "routine", "answer": {"location": "same_file"}, "reasoning": "ok", "summary": "ok"},
                {"verdict": "reject", "reason": "Wrong file.", "summary": ""},
            ],
        )
        rec_rej = auto_answer.resolve_question(
            repo="Clock", repo_path=self.repo_path, source_kind="batch", source_id="b1",
            task_id="Clock:t1", lineage_id="", session_id="ses_s4", form_id="form_1",
            client=c_rej, model=None, poll_interval_s=0.01,
        )
        self.assertEqual(rec_rej.status, "escalated")
        self.assertEqual(rec_rej.verifier_verdict, "reject")
        self.assertEqual(c_rej.replies, [])

        # 5. Corrupt JSON retries once and succeeds on attempt 2
        c_retry = _FakeClient(
            forms=[self.sample_form],
            agent_outputs=[
                "{not json",
                {"significance": "routine", "answer": {"location": "same_file"}, "reasoning": "ok", "summary": "Retried ok"},
                {"verdict": "approve", "reason": "ok", "summary": "Retried ok"},
            ],
        )
        rec_retry = auto_answer.resolve_question(
            repo="Clock", repo_path=self.repo_path, source_kind="batch", source_id="b1",
            task_id="Clock:t1", lineage_id="", session_id="ses_s5", form_id="form_1",
            client=c_retry, model=None, poll_interval_s=0.01,
        )
        self.assertEqual(rec_retry.status, "answered")
        self.assertEqual(len(c_retry.sessions), 3)

        # 6. Unexpected internal exception fails closed to "escalated" (never stuck in "resolving")
        class _BoomClient(_FakeClient):
            def forms(self, sid, ok404=False):
                raise RuntimeError("unexpected malformed response")

        rec_boom = auto_answer.resolve_question(
            repo="Clock", repo_path=self.repo_path, source_kind="batch", source_id="b1",
            task_id="Clock:t1", lineage_id="", session_id="ses_s6", form_id="form_1",
            client=_BoomClient(), model=None, poll_interval_s=0.01,
        )
        self.assertEqual(rec_boom.status, "escalated")
        self.assertIn("RuntimeError", rec_boom.verifier_reason)
        self.assertFalse(auto_answer.has_resolving_for_session("ses_s6"))

    def test_validate_answer_enforces_required_fields_and_option_values(self):
        fields = self.sample_form["fields"]
        self.assertEqual(
            auto_answer.validate_answer(fields, {"location": "same_file"}),
            {"location": "same_file"},
        )
        # Option value not in allowed set -> None
        self.assertIsNone(auto_answer.validate_answer(fields, {"location": "invalid_opt"}))
        # Missing required field -> None
        self.assertIsNone(auto_answer.validate_answer(fields, {}))
        # Blank string -> None
        self.assertIsNone(auto_answer.validate_answer(fields, {"location": "   "}))
        # Free-form field accepts non-empty string
        free_fields = [{"key": "note", "title": "Reason"}]
        self.assertEqual(auto_answer.validate_answer(free_fields, {"note": "Use existing token"}), {"note": "Use existing token"})

    def test_routine_question_approved_by_verifier_replies_and_logs_decision(self):
        c = _FakeClient(
            forms=[self.sample_form],
            messages=[{"type": "assistant", "content": [{"type": "text", "text": "Checking helper placement"}]}],
            agent_outputs=[
                {
                    "significance": "routine",
                    "answer": {"location": "same_file"},
                    "reasoning": "Single call site in TimerScreen.kt; keep local per guidelines.",
                    "summary": "Kept timer helper private inside TimerScreen.kt",
                },
                {
                    "verdict": "approve",
                    "reason": "Routine refactor with no product or contract impact.",
                    "summary": "Kept timer helper private inside TimerScreen.kt",
                },
            ],
            transient_404=True,
        )
        rec = auto_answer.resolve_question(
            repo="Clock",
            repo_path=self.repo_path,
            source_kind="batch",
            source_id="Clock-b1",
            task_id="Clock:t1",
            lineage_id="",
            session_id="ses_live",
            form_id="form_1",
            client=c,
            model=None,
            task_spec="Fix timer focus jump",
            poll_interval_s=0.01,
        )
        self.assertEqual(rec.status, "answered")
        self.assertEqual(rec.significance, "routine")
        self.assertEqual(rec.verifier_verdict, "approve")
        self.assertEqual(c.replies, [("ses_live", "form_1", {"location": "same_file"})])
        self.assertEqual(auto_answer.answered_count("ses_live"), 1)
        decs = auto_answer.decisions_for_landing("Clock", task_ids=["Clock:t1"], lineage_id="")
        self.assertEqual(len(decs), 1)
        self.assertEqual(decs[0]["summary"], "Kept timer helper private inside TimerScreen.kt")
        self.assertEqual(len(c.sessions), 2)
        for sess in c.sessions.values():
            perms = sess["permissions"]
            self.assertEqual(
                perms,
                appstate.read_only_permissions(
                    self.repo_path,
                    extra_dirs=(auto_answer.AUTO_ANSWERS_DIR,),
                ),
            )
            self.assertNotIn(appstate.development_permission(), perms)
            self.assertIn({"action": "shell", "resource": "*", "effect": "deny"}, perms)
            self.assertFalse(
                any(r.get("action") == "shell" and r.get("effect") == "allow" for r in perms),
                f"auto_answer must not grant shell access: {perms}",
            )

    def test_proposer_significant_short_circuits_verifier_and_escalates(self):
        c = _FakeClient(
            forms=[self.sample_form],
            agent_outputs=[
                {
                    "significance": "significant",
                    "answer": {"location": "new_util"},
                    "reasoning": "Changes global Call key role.",
                    "summary": "Needs human call on Call key role",
                },
            ],
        )
        rec = auto_answer.resolve_question(
            repo="Clock",
            repo_path=self.repo_path,
            source_kind="batch",
            source_id="Clock-b1",
            task_id="Clock:t1",
            lineage_id="",
            session_id="ses_live",
            form_id="form_1",
            client=c,
            model=None,
            poll_interval_s=0.01,
        )
        self.assertEqual(rec.status, "escalated")
        self.assertEqual(rec.significance, "significant")
        self.assertEqual(len(c.sessions), 1, "verifier must not run when proposer already flagged significant")
        self.assertEqual(c.replies, [])

    def test_verifier_escalate_or_reject_never_replies_and_preserves_hint(self):
        c = _FakeClient(
            forms=[self.sample_form],
            agent_outputs=[
                {
                    "significance": "routine",
                    "answer": {"location": "same_file"},
                    "reasoning": "Looks local.",
                    "summary": "Keep local",
                },
                {
                    "verdict": "escalate",
                    "reason": "Actually alters user-visible alarm snooze default.",
                    "summary": "",
                },
            ],
        )
        rec = auto_answer.resolve_question(
            repo="Clock",
            repo_path=self.repo_path,
            source_kind="repair",
            source_id="Clock-rep1",
            task_id="",
            lineage_id="lin1",
            session_id="ses_rep",
            form_id="form_1",
            client=c,
            model=None,
            poll_interval_s=0.01,
        )
        self.assertEqual(rec.status, "escalated")
        self.assertEqual(rec.verifier_verdict, "escalate")
        self.assertIn("snooze", rec.verifier_reason)
        self.assertEqual(rec.proposer_answer, {"location": "same_file"})
        self.assertEqual(c.replies, [])

    def test_session_cap_interrupt_on_error_and_reconcile_interrupted(self):
        # Seed 2 already-answered records for ses_cap -> 3rd must escalate immediately without spawning agents
        for idx in (1, 2):
            auto_answer.save(auto_answer.AutoAnswerRecord(
                id=f"Clock-prev-{idx}", repo="Clock", source_kind="batch", source_id="b1",
                task_id="Clock:t1", lineage_id="", session_id="ses_cap", form_id=f"f{idx}",
                question_title="q", status="answered", significance="routine",
                proposer_answer={"a": "b"}, proposer_reasoning="ok",
                verifier_verdict="approve", verifier_reason="ok", summary="ok",
                started="2026-11-26T00:00:00Z", finished="2026-11-26T00:00:10Z",
            ))
        c_cap = _FakeClient(forms=[self.sample_form])
        rec_cap = auto_answer.resolve_question(
            repo="Clock", repo_path=self.repo_path, source_kind="batch", source_id="b1",
            task_id="Clock:t1", lineage_id="", session_id="ses_cap", form_id="form_1",
            client=c_cap, model=None, poll_interval_s=0.01,
        )
        self.assertEqual(rec_cap.status, "escalated")
        self.assertEqual(len(c_cap.sessions), 0)

        # Agent error interrupts session and escalates cleanly
        c_err = _FakeClient(forms=[self.sample_form], agent_outputs=["__ERROR__"])
        rec_err = auto_answer.resolve_question(
            repo="Clock", repo_path=self.repo_path, source_kind="batch", source_id="b2",
            task_id="Clock:t2", lineage_id="", session_id="ses_err", form_id="form_1",
            client=c_err, model=None, poll_interval_s=0.01,
        )
        self.assertEqual(rec_err.status, "escalated")
        self.assertEqual(len(c_err.interrupted), 1)

        # Startup reconcile marks stale resolving records escalated
        stale = auto_answer.AutoAnswerRecord(
            id="Clock-stale", repo="Clock", source_kind="batch", source_id="b3",
            task_id="Clock:t3", lineage_id="", session_id="ses_stale", form_id="f9",
            question_title="q", status="resolving", significance="",
            proposer_answer={}, proposer_reasoning="", verifier_verdict="",
            verifier_reason="", summary="", started="2026-11-26T01:00:00Z", finished="",
        )
        auto_answer.save(stale)
        self.assertEqual(auto_answer.reconcile_interrupted(), 1)
        self.assertEqual(auto_answer.load("Clock-stale").status, "escalated")

    def test_usage_recorded_for_proposer_and_verifier_attributes_repo(self):
        orig_usage_dir = usage.USAGE_DIR
        usage.USAGE_DIR = self.tmp / "usage"
        try:
            c = _FakeClient(
                forms=[self.sample_form],
                agent_outputs=[
                    {
                        "significance": "routine",
                        "answer": {"location": "same_file"},
                        "reasoning": "Local helper.",
                        "summary": "Keep helper local",
                    },
                    {
                        "verdict": "approve",
                        "reason": "Routine refactor.",
                        "summary": "Keep helper local",
                    },
                ],
            )
            rec = auto_answer.resolve_question(
                repo="Clock",
                repo_path=self.repo_path,
                source_kind="batch",
                source_id="Clock-b1",
                task_id="Clock:t1",
                lineage_id="",
                session_id="ses_live",
                form_id="form_1",
                client=c,
                model=None,
                poll_interval_s=0.01,
            )
            self.assertEqual(rec.status, "answered")
            records, _ = usage.load_all()
            by_role = {r.role: r for r in records}
            self.assertIn("auto_answer_proposer", by_role)
            self.assertIn("auto_answer_verifier", by_role)
            self.assertEqual(by_role["auto_answer_proposer"].repo, "Clock")
            self.assertEqual(by_role["auto_answer_verifier"].repo, "Clock")
        finally:
            usage.USAGE_DIR = orig_usage_dir


if __name__ == "__main__":
    unittest.main()
