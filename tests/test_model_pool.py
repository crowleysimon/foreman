"""Tests for model_pool.py and all three free-model phases:
- Phase 1: free_pool config, round-robin + cooldown, summaries/critique/auto-answer routing
- Phase 2: peak-hour free-only shift in autopilot & separate free session accounting
- Phase 3: free first-attempt for small tasks + paid escalation on failure/repair
"""
from __future__ import annotations

import dataclasses
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import auto_answer
import autopilot
import batch as batch_mod
import critique
import dispatch
import landing
import model_pool
import opencode_client
import probe
import proposals
import registry
import repair
import state as sweep_state
from sweepbridge import Task, save_queue


class _FakeClient:
    """Minimal OpenCode client stub for testing model routing and rate-limit retries."""

    def __init__(self, *, fail_models: dict[str, Exception] | None = None,
                 prompt_fail_models: dict[str, Exception] | None = None,
                 forms_by_sid: dict[str, list[dict]] | None = None,
                 json_reply_by_model: dict[str, dict] | None = None):
        self.fail_models = fail_models or {}
        self.prompt_fail_models = prompt_fail_models or {}
        self.forms_by_sid = forms_by_sid or {}
        self.json_reply_by_model = json_reply_by_model or {}
        self.created: list[tuple[str, dict | None]] = []
        self._sid_model: dict[str, str] = {}
        self._prompted: dict[str, list[str]] = {}
        self._counter = 0

    def create_session(self, directory: Path, title: str, model: dict | None = None,
                       permissions: list | None = None) -> str:
        key = registry.format_model(model) if isinstance(model, dict) else ""
        self.created.append((title, model))
        if key in self.fail_models:
            raise self.fail_models[key]
        self._counter += 1
        sid = f"sid-{self._counter}"
        self._sid_model[sid] = key
        return sid

    def prompt(self, session_id: str, text: str) -> None:
        key = self._sid_model.get(session_id, "")
        if key in self.prompt_fail_models:
            raise self.prompt_fail_models[key]
        self._prompted.setdefault(session_id, []).append(text)
        # If this is an auto_answer agent and we have a canned JSON reply, write it to the out path
        if key in self.json_reply_by_model:
            for line in text.splitlines():
                if ".json" in line and "/" in line:
                    for token in line.split():
                        clean = token.strip("`'\",.:;")
                        if clean.endswith(".json") and clean.startswith("/"):
                            Path(clean).parent.mkdir(parents=True, exist_ok=True)
                            Path(clean).write_text(
                                json.dumps(self.json_reply_by_model[key]),
                                encoding="utf-8",
                            )
                            break

    def messages(self, session_id: str) -> list[dict]:
        if session_id in self._prompted:
            return [{"type": "user", "text": self._prompted[session_id][-1]},
                    {"type": "idle", "outcome": "succeeded"}]
        return []

    def forms(self, session_id: str, ok404: bool = False) -> list[dict]:
        return list(self.forms_by_sid.get(session_id, []))

    def permissions(self, session_id: str, ok404: bool = False) -> list[dict]:
        return []

    def session(self, session_id: str) -> dict:
        return {"id": session_id, "cost": 0.0}

    def reply_form(self, session_id: str, form_id: str, answer: dict) -> None:
        self.forms_by_sid[session_id] = []

    def interrupt(self, session_id: str) -> None:
        pass


class ModelPoolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._orig_cfg = registry.CONFIG_PATH
        self._orig_pool_state = model_pool.STATE_PATH
        self._orig_ap_state = autopilot.AUTOPILOT_STATE_PATH
        self._orig_batch = batch_mod.BATCH_DIR
        self._orig_queue = sweep_state.QUEUE_DIR
        self._orig_probes = probe.PROBES_DIR
        self._orig_crit = critique.CRITIQUE_DIR
        self._orig_props = proposals.PROPOSALS_DIR
        self._orig_aa = auto_answer.AUTO_ANSWERS_DIR
        self._orig_landings = landing.LANDINGS_DIR
        self._orig_repairs = repair.REPAIR_DIR

        registry.CONFIG_PATH = self.tmp / "foreman.json"
        model_pool.STATE_PATH = self.tmp / "model_pool_state.json"
        autopilot.AUTOPILOT_STATE_PATH = self.tmp / "autopilot_state.json"
        batch_mod.BATCH_DIR = self.tmp / "batches"
        sweep_state.QUEUE_DIR = self.tmp / "queues"
        probe.PROBES_DIR = self.tmp / "probes"
        critique.CRITIQUE_DIR = self.tmp / "critiques"
        proposals.PROPOSALS_DIR = self.tmp / "proposals"
        auto_answer.AUTO_ANSWERS_DIR = self.tmp / "auto_answers"
        landing.LANDINGS_DIR = self.tmp / "landings"
        repair.REPAIR_DIR = self.tmp / "repairs"

        (self.tmp / "Clock").mkdir()
        registry.CONFIG_PATH.write_text(json.dumps({
            "apps": {
                "Clock": {"path": str(self.tmp / "Clock"), "package": "com.crowleysimon.clock"},
            },
            "model": "paid/smart-model",
            "reviewer_model": "paid/reviewer-model",
            "free_pool": ["free/model-a", "free/model-b"],
            "free_dispatch": True,
        }), encoding="utf-8")

    def tearDown(self):
        registry.CONFIG_PATH = self._orig_cfg
        model_pool.STATE_PATH = self._orig_pool_state
        autopilot.AUTOPILOT_STATE_PATH = self._orig_ap_state
        batch_mod.BATCH_DIR = self._orig_batch
        sweep_state.QUEUE_DIR = self._orig_queue
        probe.PROBES_DIR = self._orig_probes
        critique.CRITIQUE_DIR = self._orig_crit
        proposals.PROPOSALS_DIR = self._orig_props
        auto_answer.AUTO_ANSWERS_DIR = self._orig_aa
        landing.LANDINGS_DIR = self._orig_landings
        repair.REPAIR_DIR = self._orig_repairs

    # ---- Phase 1: Registry & Pool ----

    def test_registry_loads_dedups_and_saves_free_pool(self):
        reg = registry.load()
        self.assertTrue(reg.has_free_pool())
        self.assertEqual(
            [registry.format_model(m) for m in reg.free_pool],
            ["free/model-a", "free/model-b"],
        )

        saved = registry.save_free_pool(["free/x", "free/y", "free/x"])
        self.assertEqual(len(saved), 2)
        self.assertEqual(
            [registry.format_model(m) for m in registry.load().free_pool],
            ["free/x", "free/y"],
        )

        cleared = registry.save_free_pool([])
        self.assertEqual(cleared, ())
        self.assertFalse(registry.load().has_free_pool())

    def test_round_robin_and_cooldown_rotation(self):
        reg = registry.load()
        t0 = datetime(2026, 11, 30, 2, 0, tzinfo=timezone.utc)

        m1 = model_pool.pick_free(reg.free_pool, now=t0)
        m2 = model_pool.pick_free(reg.free_pool, now=t0)
        m3 = model_pool.pick_free(reg.free_pool, now=t0)
        self.assertEqual(registry.format_model(m1), "free/model-a")
        self.assertEqual(registry.format_model(m2), "free/model-b")
        self.assertEqual(registry.format_model(m3), "free/model-a")

        # Mark model-a cooling down -> only model-b is picked
        model_pool.mark_cooldown(m1, "HTTP 429 rate limit exceeded", now=t0)
        self.assertTrue(model_pool.is_cooling_down(m1, now=t0))
        self.assertEqual(
            registry.format_model(model_pool.pick_free(reg.free_pool, now=t0)),
            "free/model-b",
        )

        # Mark model-b cooling down with daily limit -> pool exhausted until expiry
        model_pool.mark_cooldown(m2, "daily quota reached", now=t0)
        self.assertIsNone(model_pool.pick_free(reg.free_pool, now=t0))
        self.assertFalse(model_pool.has_available_free(reg.free_pool, now=t0))

        # After 25 minutes, model-a recovers (20m default) while model-b waits for UTC midnight
        t1 = t0 + timedelta(minutes=25)
        self.assertFalse(model_pool.is_cooling_down(m1, now=t1))
        self.assertTrue(model_pool.is_cooling_down(m2, now=t1))
        self.assertEqual(
            registry.format_model(model_pool.pick_free(reg.free_pool, now=t1)),
            "free/model-a",
        )

        # After UTC midnight, model-b recovers too
        t2 = datetime(2026, 12, 1, 0, 1, tzinfo=timezone.utc)
        self.assertFalse(model_pool.is_cooling_down(m2, now=t2))

    def test_record_outcome_prefers_the_model_that_has_worked(self):
        reg = registry.load()
        t0 = datetime(2026, 11, 30, 2, 0, tzinfo=timezone.utc)
        a = registry.parse_model("free/model-a")
        b = registry.parse_model("free/model-b")

        # model-a is the chronic one; model-b has done the work.
        model_pool.record_outcome(a, ok=False)
        model_pool.record_outcome(a, ok=False)
        model_pool.record_outcome(b, ok=True)
        model_pool.record_outcome(b, ok=True)

        self.assertEqual(
            registry.format_model(model_pool.pick_free(reg.free_pool, now=t0)),
            "free/model-b",
        )
        status = {row["model"]: row for row in model_pool.pool_status(reg.free_pool, now=t0)}
        self.assertEqual(status["free/model-a"]["ok"], 0)
        self.assertEqual(status["free/model-a"]["fail"], 2)
        self.assertLess(status["free/model-a"]["score"], status["free/model-b"]["score"])

    def test_a_pool_of_chronic_failers_reads_as_exhausted(self):
        reg = registry.load()
        t0 = datetime(2026, 11, 30, 2, 0, tzinfo=timezone.utc)
        for key in ("free/model-a", "free/model-b"):
            m = registry.parse_model(key)
            model_pool.record_outcome(m, ok=False)
            model_pool.record_outcome(m, ok=False)

        self.assertIsNone(model_pool.pick_free(reg.free_pool, now=t0))
        self.assertFalse(model_pool.has_available_free(reg.free_pool, now=t0))

        # Clearing cooldowns is also a fresh start for the ranking.
        model_pool.clear_cooldown()
        self.assertIsNotNone(model_pool.pick_free(reg.free_pool, now=t0))
        self.assertTrue(model_pool.has_available_free(reg.free_pool, now=t0))

    def test_resolve_for_role_separates_free_and_paid_roles(self):
        reg = registry.load()
        t0 = datetime(2026, 11, 30, 2, 0, tzinfo=timezone.utc)

        m, tier = model_pool.resolve_for_role(reg, "summary", now=t0)
        self.assertEqual(tier, "free")
        self.assertEqual(registry.format_model(m), "free/model-a")

        # Reviewers always stay on paid reviewer_model
        rm, rtier = model_pool.resolve_for_role(reg, "autoland_review", now=t0)
        self.assertEqual(rtier, "paid")
        self.assertEqual(registry.format_model(rm), "paid/reviewer-model")

        # Exhaust free pool -> paid fallback when allowed, exhausted when not
        for fm in reg.free_pool:
            model_pool.mark_cooldown(fm, "429", now=t0)
        fb, fbtier = model_pool.resolve_for_role(reg, "critique", allow_paid_fallback=True, now=t0)
        self.assertEqual(fbtier, "paid")
        self.assertEqual(registry.format_model(fb), "paid/smart-model")

        ex, extier = model_pool.resolve_for_role(reg, "critique", allow_paid_fallback=False, now=t0)
        self.assertIsNone(ex)
        self.assertEqual(extier, "exhausted")

    def test_critique_start_records_tier_and_marks_cooldown_on_429(self):
        reg = registry.load()
        client = _FakeClient(
            fail_models={"free/model-a": opencode_client.ServiceError(429, "rate limit")},
        )
        with self.assertRaises(opencode_client.ServiceError):
            critique.start(
                "Clock", self.tmp / "Clock", "run-1", ["0001.png"], {"home": 1},
                client, reg.free_pool[0], [], model_tier="free",
            )
        self.assertTrue(model_pool.is_cooling_down("free/model-a"))

        # Next model succeeds and persists model + model_tier
        c = critique.start(
            "Clock", self.tmp / "Clock", "run-1", ["0001.png"], {"home": 1},
            client, reg.free_pool[1], [], model_tier="free",
        )
        loaded = critique.load(c.id)
        self.assertEqual(loaded.model, "free/model-b")
        self.assertEqual(loaded.model_tier, "free")

    def test_auto_answer_uses_free_proposer_with_rate_limit_fallback_and_paid_verifier(self):
        reg = registry.load()
        form = {
            "id": "f1",
            "title": "Use default spacing?",
            "fields": [{"key": "choice", "options": [{"value": "yes"}, {"value": "no"}]}],
        }
        client = _FakeClient(
            fail_models={"free/model-a": opencode_client.ServiceError(429, "429 too many requests")},
            forms_by_sid={"live-sid": [form]},
            json_reply_by_model={
                "paid/smart-model": {
                    "significance": "routine",
                    "answer": {"choice": "yes"},
                    "reasoning": "Matches guidelines",
                    "summary": "Use default spacing",
                },
                "paid/reviewer-model": {
                    "verdict": "approve",
                    "reason": "Routine and safe",
                },
            },
        )
        rec = auto_answer.resolve_question(
            repo="Clock",
            repo_path=self.tmp / "Clock",
            source_kind="batch",
            source_id="b1",
            task_id="Clock:t1",
            lineage_id="",
            session_id="live-sid",
            form_id="f1",
            client=client,
            model=reg.free_pool[0],
            reviewer_model=reg.effective_reviewer_model(),
            proposer_fallback=reg.model,
            proposer_tier="free",
            poll_interval_s=0.01,
            timeout_s=5.0,
        )
        self.assertEqual(rec.status, "answered")
        self.assertTrue(model_pool.is_cooling_down("free/model-a"))
        created_models = [registry.format_model(m) for _, m in client.created]
        self.assertEqual(
            created_models,
            ["free/model-a", "paid/smart-model", "paid/reviewer-model"],
        )

    # ---- Phase 2: Peak-hour Free Shift ----

    def test_autopilot_shift_mode_runs_free_only_during_peak_hours(self):
        reg = registry.load()
        peak = datetime(2026, 11, 25, 2, 0, tzinfo=timezone.utc)      # Wed 02:00 UTC peak
        off_peak = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)  # Sat off-peak
        cfg = autopilot.AutopilotConfig(
            enabled=True, off_peak_only=True, free_peak_shift=True,
            min_free_gb=10.0,
        )

        # Peak + available free pool -> free_only
        mode, reason = autopilot.shift_mode(
            cfg, reg, now=peak, free_gb=50.0,
        )
        self.assertEqual(mode, "free_only")
        self.assertIn("free-only", reason)

        # Peak + empty free pool -> paused (overtime peak hours)
        empty_reg = dataclasses.replace(reg, free_pool=())
        mode_empty, r_empty = autopilot.shift_mode(
            cfg, empty_reg, now=peak, free_gb=50.0,
        )
        self.assertEqual(mode_empty, "paused")
        self.assertIn("peak", r_empty)

        # Off-peak -> full
        mode_off, _ = autopilot.shift_mode(
            cfg, reg, now=off_peak, free_gb=50.0,
        )
        self.assertEqual(mode_off, "full")

    def test_today_usage_separates_free_sessions_from_paid_caps(self):
        day = datetime(2026, 11, 26, 10, 0, tzinfo=timezone.utc)
        b = batch_mod.new_batch("Clock", ["Clock:t1", "Clock:t2"], "2026-11-26T08:00:00Z")
        b = dataclasses.replace(b, entries=(
            dataclasses.replace(b.entries[0], status="done", cost=0.0, model="free/model-a", model_tier="free"),
            dataclasses.replace(b.entries[1], status="done", cost=0.25, model="paid/smart-model", model_tier="paid"),
        ))
        batch_mod.save(b)
        critique.save(critique.Critique(
            id="Clock-c1", repo="Clock", session_id="s1", status="done",
            note="", question=None, started="2026-11-26T09:00:00Z", bundle="run-1",
            model="free/model-b", model_tier="free",
        ))
        used = autopilot.today_usage(day)
        self.assertEqual(used["tasks"], 1)
        self.assertEqual(used["sessions"], 1)
        self.assertEqual(used["free_tasks"], 1)
        self.assertEqual(used["free_sessions"], 2)
        self.assertAlmostEqual(used["cost_usd"], 0.25)

    # ---- Phase 3: Small-task Free First-Attempt & Paid Escalation ----

    def test_small_task_classification_and_paid_escalation(self):
        reg = registry.load()
        p_small = proposals.Proposal(
            id="Clock:proposal:s1", repo="Clock", title="Tighten padding",
            argument="why", refs=(), source="critique", priority="S2",
            effort="S", task_id="Clock:p-small",
        )
        p_large = proposals.Proposal(
            id="Clock:proposal:l1", repo="Clock", title="Rewrite sync",
            argument="why", refs=(), source="critique", priority="S2",
            effort="L", task_id="Clock:p-large",
        )
        p_prop = proposals.Proposal(
            id="Clock:proposal:pr1", repo="Clock", title="Propagate helper",
            argument="why", refs=(), source="propagation", priority="S2",
            effort="M", task_id="Clock:p-prop",
        )
        proposals.save("Clock", [p_small, p_large, p_prop])

        t_s3 = Task(id="Clock:s3", repo="Clock", finding_id="f1", rule_id="s5", severity="S3", summary="Minor", evidence=(), attempts=0, status="pending")
        t_s1 = Task(id="Clock:s1", repo="Clock", finding_id="f2", rule_id="s5", severity="S1", summary="Crash", evidence=(), attempts=0, status="pending")
        t_retry = Task(id="Clock:s3r", repo="Clock", finding_id="f3", rule_id="s5", severity="S3", summary="Retry", evidence=(), attempts=1, status="pending")
        t_plan = Task(id="Clock:plan1", repo="Clock", finding_id="f4", rule_id="plan-task", severity="S3", summary="Plan step", evidence=(), attempts=0, status="pending")
        t_p_small = Task(id="Clock:p-small", repo="Clock", finding_id=p_small.id, rule_id=proposals.PROPOSAL_RULE, severity="S2", summary=p_small.title, evidence=(), attempts=0, status="pending")
        t_p_large = Task(id="Clock:p-large", repo="Clock", finding_id=p_large.id, rule_id=proposals.PROPOSAL_RULE, severity="S2", summary=p_large.title, evidence=(), attempts=0, status="pending")
        t_p_prop = Task(id="Clock:p-prop", repo="Clock", finding_id=p_prop.id, rule_id=proposals.PROPOSAL_RULE, severity="S2", summary=p_prop.title, evidence=(), attempts=0, status="pending")

        self.assertTrue(model_pool.is_small_task("Clock", t_s3))
        self.assertTrue(model_pool.is_small_task("Clock", t_p_small))
        self.assertTrue(model_pool.is_small_task("Clock", t_p_prop))
        self.assertFalse(model_pool.is_small_task("Clock", t_s1))
        self.assertFalse(model_pool.is_small_task("Clock", t_retry))
        self.assertFalse(model_pool.is_small_task("Clock", t_plan))
        self.assertFalse(model_pool.is_small_task("Clock", t_p_large))

        # First attempt for S3 gets free model
        m, tier = model_pool.select_dispatch_model(reg, "Clock", t_s3)
        self.assertEqual(tier, "free")
        self.assertTrue(registry.format_model(m).startswith("free/"))

        # After a failed free attempt in batch history, escalates directly to paid!
        b = batch_mod.new_batch("Clock", ["Clock:s3"], "2026-11-30T01:00:00Z")
        b = dataclasses.replace(b, entries=(
            dataclasses.replace(b.entries[0], status="failed", model="free/model-a", model_tier="free"),
        ))
        batch_mod.save(b)

        m2, tier2 = model_pool.select_dispatch_model(reg, "Clock", t_s3)
        self.assertEqual(tier2, "paid")
        self.assertEqual(registry.format_model(m2), "paid/smart-model")

        # In free_only mode, escalated tasks are skipped (exhausted) rather than spending paid tokens
        m3, tier3 = model_pool.select_dispatch_model(reg, "Clock", t_s3, free_only=True)
        self.assertIsNone(m3)
        self.assertEqual(tier3, "exhausted")

    def test_pick_small_bug_task_filters_to_s3_first_attempts(self):
        reg = registry.load()
        save_queue("Clock", [
            Task(id="Clock:s1", repo="Clock", finding_id="f1", rule_id="s5", severity="S1", summary="Urgent", evidence=(), attempts=0, status="pending"),
            Task(id="Clock:s3", repo="Clock", finding_id="f2", rule_id="s5", severity="S3", summary="Small", evidence=(), attempts=0, status="pending"),
        ])
        picked = autopilot.pick_small_bug_task(reg, set())
        self.assertIsNotNone(picked)
        repo, task = picked
        self.assertEqual(repo, "Clock")
        self.assertEqual(task.id, "Clock:s3")

        disabled = dataclasses.replace(reg, free_dispatch=False)
        self.assertIsNone(autopilot.pick_small_bug_task(disabled, set()),
                          "no small-task pick when free dispatch is off")

    def test_dispatch_start_entry_rotates_free_pool_on_429_then_falls_back_to_paid(self):
        reg = registry.load()
        save_queue("Clock", [
            Task(id="Clock:s3", repo="Clock", finding_id="f1", rule_id="s5", severity="S3", summary="Minor", evidence=(), attempts=0, status="pending"),
        ])
        b = batch_mod.new_batch("Clock", ["Clock:s3"], "2026-11-30T01:00:00Z")
        batch_mod.save(b)

        # Stub worktree setup and preconditions so we don't need a real git repo here
        orig_wt = dispatch.ensure_worktree
        orig_pre = dispatch.check_preconditions
        dispatch.ensure_worktree = lambda repo, path, base_branch="": Path(path)
        dispatch.check_preconditions = lambda repo, path: None
        try:
            client = _FakeClient(
                fail_models={
                    "free/model-a": opencode_client.ServiceError(429, "rate limit"),
                    "free/model-b": opencode_client.ServiceError(429, "quota exceeded"),
                },
            )
            out = dispatch.start_entry(
                b.id, "Clock:s3", client, self.tmp / "Clock",
                model=reg.free_pool[0],
                model_tier="free",
                free_pool=reg.free_pool,
                paid_fallback=reg.model,
            )
        finally:
            dispatch.ensure_worktree = orig_wt
            dispatch.check_preconditions = orig_pre

        e = out.entries[0]
        self.assertEqual(e.status, "running")
        self.assertEqual(e.model, "paid/smart-model")
        self.assertEqual(e.model_tier, "paid")
        self.assertTrue(model_pool.is_cooling_down("free/model-a"))
        self.assertTrue(model_pool.is_cooling_down("free/model-b"))


if __name__ == "__main__":
    unittest.main()


class ModelPoolDiscoveryAndClassificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._orig_state = model_pool.STATE_PATH
        model_pool.STATE_PATH = self.root / "model_pool_state.json"

    def tearDown(self) -> None:
        model_pool.STATE_PATH = self._orig_state
        self._tmp.cleanup()

    def test_discover_from_catalog_filters_provider_active_tools_zero_cost_and_exclude(self) -> None:
        catalog = [
            {"providerID": "opencode", "modelID": "hy4-flash-free", "status": "active",
             "enabled": True, "capabilities": {"tools": True},
             "cost": [{"input": 0, "output": 0}]},
            {"providerID": "opencode-go", "modelID": "beam-contributor", "status": "active",
             "enabled": True, "capabilities": {"tools": True},
             "cost": [{"input": 0, "output": 0}]},
            {"providerID": "opencode", "modelID": "paid-model", "status": "active",
             "enabled": True, "capabilities": {"tools": True},
             "cost": [{"input": 0.5, "output": 1.0}]},
            {"providerID": "opencode", "modelID": "no-tools-free", "status": "active",
             "enabled": True, "capabilities": {"tools": False},
             "cost": [{"input": 0, "output": 0}]},
            {"providerID": "opencode", "modelID": "inactive-free", "status": "inactive",
             "enabled": True, "capabilities": {"tools": True},
             "cost": [{"input": 0, "output": 0}]},
            {"providerID": "opencode", "modelID": "disabled-free", "status": "active",
             "enabled": False, "capabilities": {"tools": True},
             "cost": [{"input": 0, "output": 0}]},
            {"providerID": "google", "modelID": "gemma-4-31b-it", "status": "active",
             "enabled": True, "capabilities": {"tools": True},
             "cost": [{"input": 0, "output": 0}]},
        ]
        found = model_pool.discover_from_catalog(
            catalog,
            providers=("opencode", "opencode-go"),
            exclude=("opencode/hy4-flash-free",),
        )
        keys = [registry.format_model(m) for m in found]
        self.assertEqual(keys, ["opencode-go/beam-contributor"])

    def test_sync_discovered_pool_preserves_cache_on_empty_catalog(self) -> None:
        catalog = [
            {"providerID": "opencode", "modelID": "big-pickle", "status": "active",
             "enabled": True, "capabilities": {"tools": True},
             "cost": [{"input": 0, "output": 0}]},
        ]
        first = model_pool.sync_discovered_pool(catalog)
        self.assertEqual([registry.format_model(m) for m in first], ["opencode/big-pickle"])
        second = model_pool.sync_discovered_pool([])
        self.assertEqual([registry.format_model(m) for m in second], ["opencode/big-pickle"])

    def test_effective_free_pool_auto_vs_manual_and_legacy_fallback(self) -> None:
        legacy_reg = registry.Registry(
            apps={},
            free_pool=(registry.parse_model("opencode/legacy-free"),),
            free_pool_mode="auto",
        )
        # No discovery cached yet -> falls back to legacy reg.free_pool
        self.assertEqual(
            [registry.format_model(m) for m in model_pool.effective_free_pool(legacy_reg)],
            ["opencode/legacy-free"],
        )
        # Once discovered cache is populated -> auto mode uses discovered minus exclude
        model_pool.sync_discovered_pool([
            {"providerID": "opencode", "modelID": "m1-free", "status": "active",
             "enabled": True, "capabilities": {"tools": True}, "cost": [{"input": 0, "output": 0}]},
            {"providerID": "opencode", "modelID": "m2-free", "status": "active",
             "enabled": True, "capabilities": {"tools": True}, "cost": [{"input": 0, "output": 0}]},
        ])
        auto_reg = dataclasses.replace(legacy_reg, free_pool_exclude=("opencode/m1-free",))
        self.assertEqual(
            [registry.format_model(m) for m in model_pool.effective_free_pool(auto_reg)],
            ["opencode/m2-free"],
        )
        manual_reg = dataclasses.replace(auto_reg, free_pool_mode="manual")
        self.assertEqual(
            [registry.format_model(m) for m in model_pool.effective_free_pool(manual_reg)],
            ["opencode/legacy-free"],
        )

    def test_extract_session_error_reads_real_opencode_shapes(self) -> None:
        msgs_no_route = [
            {"type": "user", "text": "hi"},
            {"type": "idle", "outcome": "failed",
             "error": {"type": "provider.no-route", "message": "Model unavailable: opencode-go/beam-free"}},
        ]
        self.assertIn("provider.no-route", model_pool.extract_session_error(msgs_no_route))

        msgs_400 = [
            {"type": "user", "text": "hi"},
            {"type": "idle", "outcome": "failed",
             "error": {"type": "provider.invalid-request",
                       "message": "Upstream request failed: Model is unavailable.", "status": 400}},
        ]
        self.assertIn("Model is unavailable", model_pool.extract_session_error(msgs_400))

        msgs_free_limit = [
            {"type": "idle", "outcome": "failed",
             "error": {"type": "provider.free-limit",
                       "message": "Free usage limit reached.", "status": 429,
                       "response": {"body": '{"error":{"type":"FreeUsageLimitError"}}'}}},
        ]
        err = model_pool.extract_session_error(msgs_free_limit)
        self.assertIn("provider.free-limit", err)
        self.assertIn("FreeUsageLimitError", err)

    def test_classify_error_taxonomy(self) -> None:
        self.assertEqual(model_pool.classify_error("provider.free-limit: Free usage limit reached"), "free_limit")
        self.assertEqual(model_pool.classify_error("provider.no-route: Model unavailable: opencode-go/beam-free"), "model_unavailable")
        self.assertEqual(model_pool.classify_error("Upstream request failed: Model is unavailable."), "model_unavailable")
        self.assertEqual(model_pool.classify_error("HTTP 403 Forbidden: model blocked"), "model_unavailable")
        self.assertEqual(model_pool.classify_error("HTTP 429 Too Many Requests"), "rate_limit")
        self.assertEqual(model_pool.classify_error("context length exceeded"), "context_limit")
        self.assertEqual(model_pool.classify_error("unit test failed: expected 1 got 2"), "")

    def test_record_failure_tiered_cooldowns_and_provider_backoff(self) -> None:
        now = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
        m_a = registry.parse_model("opencode/a-free")
        m_b = registry.parse_model("opencode/b-free")
        m_c = registry.parse_model("opencode/c-free")
        m_go = registry.parse_model("opencode-go/beam-contributor")
        pool = (m_a, m_b, m_c, m_go)

        # model_unavailable -> 6h cooldown
        kind = model_pool.record_failure(m_a, "provider.no-route: Model unavailable", now=now)
        self.assertEqual(kind, "model_unavailable")
        self.assertTrue(model_pool.is_cooling_down(m_a, now=now + timedelta(hours=5)))
        self.assertFalse(model_pool.is_cooling_down(m_a, now=now + timedelta(hours=7)))

        # context_limit -> no global cooldown
        self.assertEqual(model_pool.record_failure(m_b, "context length exceeded", now=now), "context_limit")
        self.assertFalse(model_pool.is_cooling_down(m_b, now=now))

        # 2 distinct opencode models hitting free_limit within 10m -> provider-level cooldown
        model_pool.clear_cooldown()
        model_pool.record_failure(m_a, "provider.free-limit: Free usage limit reached", now=now)
        model_pool.record_failure(m_b, "provider.free-limit: Free usage limit reached", now=now + timedelta(minutes=2))
        picked = model_pool.pick_free(pool, now=now + timedelta(minutes=3))
        self.assertEqual(registry.format_model(picked), "opencode-go/beam-contributor")
        self.assertFalse(model_pool.has_available_free((m_a, m_b, m_c), now=now + timedelta(minutes=3)))

    def test_registry_loads_legacy_config_without_free_pool_mode(self) -> None:
        cfg_path = self.root / "foreman.json"
        cfg_path.write_text(json.dumps({
            "apps": {},
            "free_pool": ["opencode/big-pickle"],
        }), encoding="utf-8")
        reg = registry.load(cfg_path)
        self.assertEqual(reg.free_pool_mode, "auto")
        self.assertEqual(reg.free_pool_providers, ("opencode", "opencode-go"))
        self.assertEqual(reg.free_pool_exclude, ())
        self.assertFalse(reg.free_dispatch)

    def test_free_dispatch_is_opt_in(self) -> None:
        cfg_path = self.root / "no-free-dispatch.json"
        cfg_path.write_text(json.dumps({
            "apps": {},
            "model": "paid/smart-model",
            "free_pool": ["free/model-a"],
        }), encoding="utf-8")
        reg = registry.load(cfg_path)
        task = Task(id="Clock:s3", repo="Clock", finding_id="f2", rule_id="s5",
                    severity="S3", summary="Small", evidence=(),
                    attempts=0, status="pending")

        m, tier = model_pool.select_dispatch_model(reg, "Clock", task)
        self.assertEqual(tier, "paid")
        self.assertEqual(registry.format_model(m), "paid/smart-model")

        m, tier = model_pool.select_dispatch_model(reg, "Clock", task,
                                                   free_only=True)
        self.assertIsNone(m)
        self.assertEqual(tier, "exhausted")

        cfg_path.write_text(json.dumps({
            "apps": {},
            "model": "paid/smart-model",
            "free_pool": ["free/model-a"],
            "free_dispatch": True,
        }), encoding="utf-8")
        enabled = registry.load(cfg_path)
        self.assertTrue(enabled.free_dispatch)
        m, tier = model_pool.select_dispatch_model(enabled, "Clock", task)
        self.assertEqual(tier, "free")

    def test_discover_from_catalog_empty_providers_returns_empty(self) -> None:
        catalog = [
            {"providerID": "google", "modelID": "gemma-4-31b-it", "status": "active",
             "enabled": True, "capabilities": {"tools": True},
             "cost": [{"input": 0, "output": 0}]},
        ]
        self.assertEqual(model_pool.discover_from_catalog(catalog, providers=()), [])

    def test_run_with_free_failover_rotates_enforces_max_and_falls_back(self) -> None:
        pool = tuple(registry.parse_model(f"opencode/free-{i}") for i in range(5))
        paid = registry.parse_model("paid/smart")
        seen: list[tuple[str, str, tuple[str, ...], int]] = []

        def fail_all_free(model, tier, tried, count):
            key = registry.format_model(model)
            seen.append((key, tier, tried, count))
            if tier == "free":
                raise opencode_client.ServiceError(429, f"rate limit on {key}")
            return "ok-paid"

        res = model_pool.run_with_free_failover(
            fail_all_free,
            model=pool[0],
            tier="free",
            free_pool=pool,
            paid_fallback=paid,
        )
        self.assertEqual(res.value, "ok-paid")
        self.assertEqual(res.tier, "paid")
        self.assertEqual(res.failovers, model_pool.MAX_FREE_FAILOVERS)
        self.assertEqual(len(res.tried_free), model_pool.MAX_FREE_FAILOVERS)
        self.assertEqual(
            [row[1] for row in seen],
            ["free"] * model_pool.MAX_FREE_FAILOVERS + ["paid"],
        )
        for key in res.tried_free:
            self.assertTrue(model_pool.is_cooling_down(key))

        # Without paid_fallback, invokes on_exhausted after MAX_FREE_FAILOVERS
        model_pool.clear_cooldown()
        exhausted_calls = []

        def always_fail_free(model, tier, tried, count):
            raise opencode_client.ServiceError(429, "rate limit")

        res_ex = model_pool.run_with_free_failover(
            always_fail_free,
            model=pool[0],
            tier="free",
            free_pool=pool,
            paid_fallback=None,
            on_exhausted=lambda kind, _txt, tried, count: (
                exhausted_calls.append((kind, tried, count)) or "queued"
            ),
        )
        self.assertTrue(res_ex.exhausted)
        self.assertEqual(res_ex.value, "queued")
        self.assertEqual(len(exhausted_calls), 1)
        self.assertEqual(exhausted_calls[0][0], "rate_limit")
        self.assertEqual(exhausted_calls[0][2], model_pool.MAX_FREE_FAILOVERS)

        # Non-failover error re-raises immediately without cooldown
        model_pool.clear_cooldown()
        with self.assertRaises(opencode_client.ServiceError):
            model_pool.run_with_free_failover(
                lambda _m, _t, _tr, _c: (_ for _ in ()).throw(
                    opencode_client.ServiceError(400, "invalid json payload")
                ),
                model=pool[0],
                tier="free",
                free_pool=pool,
                paid_fallback=paid,
            )
        self.assertFalse(model_pool.is_cooling_down(pool[0]))

        # on_failover returning False aborts cleanly without trying next model
        tried_after_abort = []
        res_abort = model_pool.run_with_free_failover(
            lambda m, _t, _tr, _c: (
                tried_after_abort.append(registry.format_model(m)),
                (_ for _ in ()).throw(opencode_client.ServiceError(429, "429")),
            ),
            model=pool[0],
            tier="free",
            free_pool=pool,
            paid_fallback=paid,
            on_failover=lambda *_args: False,
        )
        self.assertTrue(res_abort.aborted)
        self.assertEqual(len(tried_after_abort), 1)

        # Non-free tier does not fail over even on 429
        with self.assertRaises(opencode_client.ServiceError):
            model_pool.run_with_free_failover(
                always_fail_free,
                model=paid,
                tier="paid",
                free_pool=pool,
            )

    def test_classify_error_tightened_regexes_match_http_and_ignore_incidental_text(self) -> None:
        # Real HTTP / provider errors still match
        for msg in (
            "OpenCode service 401: invalid api key",
            "HTTP 401 Unauthorized: upstream provider rejected",
            "provider returned status 401",
            "OpenCode service 403: forbidden",
            "OpenCode service 404: model not found",
            "OpenCode service 404: ModelNotFoundError: foo",
            "model not found",
            "OpenCode service 404: provider model unavailable",
            "OpenCode service 404: route not found",
            "404: route not found",
            '{"status": 401, "message": "bad key"}',
            "status_code=403",
            "model deprecated",
            "model has been decommissioned",
            "HTTP 403 Forbidden: model blocked",
        ):
            self.assertEqual(model_pool.classify_error(msg), "model_unavailable", msg)

        for msg in (
            "OpenCode service 429: rate limit",
            "HTTP 429",
            "status 429",
            "429 too many requests",
            "HTTP 429 Too Many Requests",
            "status: 429",
            "OpenCode service 500: internal error",
            "HTTP 502 Bad Gateway",
            "HTTP 503 Service Unavailable",
            "rate limit exceeded",
            "quota exceeded",
            "insufficient quota",
            "capacity exceeded",
            "server overloaded",
        ):
            self.assertEqual(model_pool.classify_error(msg), "rate_limit", msg)

        # Incidental Gradle/app text and OpenCode session/local-auth errors must NOT classify or trigger cooldowns
        now = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
        m = registry.parse_model("opencode/safe-free")
        for incidental in (
            "OpenCode service 404: SessionNotFound",
            'OpenCode service 404: {"_tag": "SessionNotFound"}',
            "OpenCode service 404: session_not_found",
            "OpenCode service 404: Not Found",
            "HTTP 404 Not Found",
            "404 not found",
            "OpenCode service 401: Unauthorized",
            "HTTP 401 Unauthorized",
            "line 429 failed",
            "expected 429 got 200",
            "test assert blocked",
            "user blocked",
            "function deprecated warning",
            "disk capacity",
            "expected 404 got 200",
            "line 403 failed",
            "port 500 timeout",
        ):
            self.assertEqual(model_pool.classify_error(incidental), "", incidental)
            self.assertEqual(model_pool.record_failure(m, incidental, now=now), "")
            self.assertFalse(model_pool.is_cooling_down(m, now=now), incidental)

        # 503 is transient rate_limit cooldown (20m), NOT 6h unavailable cooldown
        model_pool.record_failure(m, "HTTP 503 Service Unavailable", now=now)
        self.assertTrue(model_pool.is_cooling_down(m, now=now + timedelta(minutes=10)))
        self.assertFalse(model_pool.is_cooling_down(m, now=now + timedelta(minutes=30)))

    def test_outcome_stats_decay_over_time_and_handle_legacy_entries(self) -> None:
        t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        a = registry.parse_model("free/model-a")
        pool = (a,)

        model_pool.record_outcome(a, ok=False, now=t0)
        model_pool.record_outcome(a, ok=False, now=t0)

        saved = json.loads(model_pool.STATE_PATH.read_text(encoding="utf-8"))
        self.assertIn("updated", saved["stats"]["free/model-a"])

        # Recent chronic failer stays at -1.0 (exhausted)
        self.assertFalse(model_pool.has_available_free(pool, now=t0 + timedelta(hours=1)))
        self.assertEqual(model_pool.pool_status(pool, now=t0 + timedelta(hours=1))[0]["score"], -1.0)

        # After 7 days (1 half-life), 2 fails decay to 1.0 -> no longer locked at -1.0
        t_7d = t0 + timedelta(days=7)
        st_7d = model_pool.pool_status(pool, now=t_7d)[0]
        self.assertGreaterEqual(st_7d["score"], 0.0)
        self.assertAlmostEqual(st_7d["fail"], 1.0, places=3)
        self.assertTrue(model_pool.has_available_free(pool, now=t_7d))
        self.assertIsNotNone(model_pool.pick_free(pool, now=t_7d))

        # After 28 days (4 half-lives), decays to negligible -> neutral 0.5
        t_28d = t0 + timedelta(days=28)
        st_28d = model_pool.pool_status(pool, now=t_28d)[0]
        self.assertEqual(st_28d["score"], 0.5)

        # Recording a success after 7 days decays prior fail count before adding ok
        model_pool.record_outcome(a, ok=True, now=t_7d)
        st_after = model_pool.pool_status(pool, now=t_7d)[0]
        self.assertAlmostEqual(st_after["fail"], 1.0, places=3)
        self.assertAlmostEqual(st_after["ok"], 1.0, places=3)
        self.assertAlmostEqual(st_after["score"], 0.5, places=3)

        # Legacy entry without `updated` loads cleanly and stays backward compatible
        model_pool.STATE_PATH.write_text(json.dumps({
            "stats": {"free/model-a": {"ok": 0, "fail": 2}},
        }), encoding="utf-8")
        st_legacy = model_pool.pool_status(pool, now=t_28d)[0]
        self.assertEqual(st_legacy["score"], -1.0)
        model_pool.record_outcome(a, ok=True, now=t_28d)
        saved_legacy = json.loads(model_pool.STATE_PATH.read_text(encoding="utf-8"))
        self.assertIn("updated", saved_legacy["stats"]["free/model-a"])
