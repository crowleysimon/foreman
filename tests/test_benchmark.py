"""Model benchmark: same task, same base tree, real Foreman proof/gate steps.

Tests run against FakeOpenCode and an injected Gradle stand-in, so they stay
offline and fast; the production path uses the same OpenCode client and real
runner functions.
"""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import benchmark
import sweepbridge  # noqa: F401 — puts sweep on sys.path
import state as sweep_state
from fake_opencode import FakeOpenCode
from opencode_client import Client, ServiceInfo
from proof import Step
from sweepbridge import Task, load_queue, save_queue


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, check=True).stdout


class ScriptedClient:
    """A Client wrapper that lets a test script agent edits and idle turns."""

    def __init__(self, real, fake: FakeOpenCode, script):
        self.real = real
        self.fake = fake
        self.script = script
        self.dirs: dict[str, Path] = {}
        self.prompts: dict[str, list[str]] = {}

    def create_session(self, directory, title, model=None, permissions=None):
        sid = self.real.create_session(directory, title, model=model,
                                       permissions=permissions)
        self.dirs[sid] = Path(directory)
        return sid

    def prompt(self, sid: str, text: str):
        self.real.prompt(sid, text)
        self.prompts.setdefault(sid, []).append(text)
        self.script(self, sid, len(self.prompts[sid]), text)

    def __getattr__(self, name):
        return getattr(self.real, name)


def task(task_id="t1", *, rule_id="review", repo="R", summary="Fix the thing"):
    return Task(id=task_id, repo=repo, rule_id=rule_id, severity="S2",
                finding_id=task_id, summary=summary,
                evidence=(("shot", "run-1:0001", summary),),
                attempts=0, status="pending")


class BenchmarkTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._queue_dir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.tmp / "queues"
        self._bench_dir = benchmark.BENCH_DIR
        benchmark.BENCH_DIR = self.tmp / "benchmarks"
        self.repo = self.tmp / "R"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "work")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "X.kt").write_text("one\n", encoding="utf-8")
        git(self.repo, "add", "X.kt")
        git(self.repo, "commit", "-qm", "init")
        self.fake = FakeOpenCode()
        self.url = self.fake.start()
        self.real_client = Client(ServiceInfo(url=self.url, password="test-pw"))

    def tearDown(self):
        self.fake.stop()
        sweep_state.QUEUE_DIR = self._queue_dir
        benchmark.BENCH_DIR = self._bench_dir
        self._tmp.cleanup()

    def fake_run(self, cmd, path):
        content = (Path(path) / "X.kt").read_text(encoding="utf-8")
        if "--tests" in cmd:
            red = content != "two\n"
            return Step(command=" ".join(cmd),
                        exit_code=1 if red else 0, stdout="", stderr="",
                        test_count=8, failures=3 if red else 0)
        if ":app:testDebugUnitTest" in cmd:
            return Step(command=" ".join(cmd), exit_code=0, stdout="",
                        stderr="", test_count=8, failures=0)
        return Step(command=" ".join(cmd), exit_code=0, stdout="",
                    stderr="", test_count=None, failures=None)

    def bump_quota(self, client):
        u = client.fake.state.usage_limits["go"]
        u["rolling"]["percent"] += 4
        u["weekly"]["percent"] += 3
        u["monthly"]["percent"] += 2

    def run_bench(self, script, *, models=("deepseek/deepseek-v4.1-flash",),
                  task_ids=("t1",), trials=1, keep_worktrees=False,
                  max_attempts=1, max_cost_usd=4.0):
        client = ScriptedClient(self.real_client, self.fake, script)
        return benchmark.run_benchmark(
            repo="R", repo_path=self.repo, model_values=list(models),
            task_ids=list(task_ids), trials=trials, base_ref="HEAD",
            client=client, run=self.fake_run,
            keep_worktrees=keep_worktrees,
            max_attempts=max_attempts, max_cost_usd=max_cost_usd,
            poll_interval_s=0.001, turn_timeout_s=5.0,
        )


class TaskSelectionTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._queue_dir = sweep_state.QUEUE_DIR
        sweep_state.QUEUE_DIR = self.tmp / "queues"

    def tearDown(self):
        sweep_state.QUEUE_DIR = self._queue_dir
        self._tmp.cleanup()

    def test_defaults_to_pending_tasks_and_honours_explicit_ids(self):
        save_queue("R", [
            task("t1"),
            task("t2", rule_id="proposal"),
            Task(id="t3", repo="R", rule_id="review", severity="S3",
                 finding_id="t3", summary="Done", evidence=(),
                 attempts=1, status="done"),
        ])
        self.assertEqual([t.id for t in benchmark.select_tasks("R")],
                         ["t1", "t2"])
        by_source = benchmark.select_tasks("R", source="proposal")
        self.assertEqual([t.id for t in by_source], ["t2"])
        explicit = benchmark.select_tasks("R", ["t3", "t1"])
        self.assertEqual([t.id for t in explicit], ["t3", "t1"])
        with self.assertRaises(ValueError):
            benchmark.select_tasks("R", ["missing"])


class ScoringTest(unittest.TestCase):
    def _row(self, model, *, trial=1, status="done", success=True,
             cost=0.0, recorded=0.0, agent_ms=1000, attempts=1,
             plan="metered"):
        return benchmark.TrialResult(
            run_id="bench", model=model, plan=plan,
            task_id="t1", task_source="review", trial=trial,
            status=status, success=success, attempts=attempts,
            note="", session_id=f"ses-{trial}",
            agent_ms=agent_ms, total_ms=agent_ms + 100,
            input_tokens=1000, output_tokens=100, reasoning_tokens=0,
            cache_read_tokens=0, cache_write_tokens=0,
            recorded_cost_usd=recorded,
            estimated_cost_usd=cost, rate_known=cost is not None,
            proof_ok=success, gate_ok=success,
            files_changed=("X.kt",), quota_before={}, quota_after={},
            quota_delta={},
        )

    def _rows(self):
        return [
            self._row("cheap", trial=1, cost=1.0, agent_ms=1000),
            self._row("cheap", trial=2, cost=1.0, agent_ms=1000),
            self._row("fast-expensive", trial=1, cost=4.0, agent_ms=500),
            self._row("fast-expensive", trial=2, cost=4.0, agent_ms=500),
            self._row("flaky", trial=1, cost=1.0, agent_ms=3000),
            self._row("flaky", trial=2, status="failed", success=False,
                      cost=1.0, agent_ms=3000),
            self._row("free-reliable", trial=1, cost=0.0, agent_ms=2000,
                      plan="free"),
            self._row("free-reliable", trial=2, cost=0.0, agent_ms=2000,
                      plan="free"),
            self._row("free-fast-flaky", trial=1, cost=0.0, agent_ms=500,
                      plan="free"),
            self._row("free-fast-flaky", trial=2, status="failed",
                      success=False, cost=0.0, agent_ms=500, plan="free"),
        ]

    def test_scores_normalise_paid_and_free_separately(self):
        summary = benchmark.summarize_results(self._rows())
        by_model = {m["model"]: m for m in summary}
        cheap = by_model["cheap"]
        fast = by_model["fast-expensive"]
        flaky = by_model["flaky"]
        free_rel = by_model["free-reliable"]
        free_flaky = by_model["free-fast-flaky"]

        # Paid tier: weights cost=0.35, correctness=0.50, speed=0.15
        # Speed uses total agent_ms / successes (best paid = 500ms).
        self.assertEqual(cheap["tier"], "paid")
        self.assertEqual(cheap["cost_score"], 100.0)
        self.assertEqual(cheap["correctness_score"], 100.0)
        self.assertEqual(cheap["speed_score"], 50.0)
        self.assertEqual(cheap["overall_score"], 92.5)
        self.assertEqual(cheap["rank"], 1)

        self.assertEqual(fast["cost_score"], 25.0)
        self.assertEqual(fast["correctness_score"], 100.0)
        self.assertEqual(fast["speed_score"], 100.0)
        self.assertEqual(fast["overall_score"], 73.75)
        self.assertEqual(fast["rank"], 2)

        # Flaky: 1/2 ok, total cost 2.0 -> 2.0/OK (cost_score 50),
        # total agent 6000ms -> 6000ms/OK (speed_score 500/6000*100 = 8.33).
        self.assertEqual(flaky["agent_ms_per_success"], 6000)
        self.assertEqual(flaky["cost_score"], 50.0)
        self.assertEqual(flaky["correctness_score"], 50.0)
        self.assertAlmostEqual(flaky["speed_score"], 8.33, places=2)
        self.assertAlmostEqual(flaky["overall_score"], 43.75, places=2)
        self.assertEqual(flaky["rank"], 3)

        # Free tier: ranked independently (ranks 1..2), cost excluded,
        # re-normalised weights: corr = 0.50/0.65, speed = 0.15/0.65.
        # Best free agent_ms_per_success = min(2000, 1000) = 1000.
        self.assertEqual(free_rel["tier"], "free")
        self.assertEqual(free_rel["correctness_score"], 100.0)
        self.assertEqual(free_rel["speed_score"], 50.0)
        self.assertEqual(free_rel["rank"], 1)

        self.assertEqual(free_flaky["tier"], "free")
        self.assertEqual(free_flaky["agent_ms_per_success"], 1000)
        self.assertEqual(free_flaky["correctness_score"], 50.0)
        self.assertEqual(free_flaky["speed_score"], 100.0)
        self.assertEqual(free_flaky["rank"], 2)
        self.assertGreater(free_rel["overall_score"], free_flaky["overall_score"])

        # Paid rows come first (ranked 1..3), then free rows (ranked 1..2).
        self.assertEqual([m["model"] for m in summary], [
            "cheap", "fast-expensive", "flaky",
            "free-reliable", "free-fast-flaky",
        ])

    def test_ranking_can_be_switched_to_cost_correctness_or_speed(self):
        by_cost = benchmark.summarize_results(self._rows(), rank_by="cost")
        paid_cost = [m for m in by_cost if m["tier"] == "paid"]
        free_cost = [m for m in by_cost if m["tier"] == "free"]
        self.assertEqual([m["model"] for m in paid_cost],
                         ["cheap", "flaky", "fast-expensive"])
        self.assertEqual(paid_cost[0]["ranks"]["cost"], 1)
        # Free models fall back to overall when rank_by="cost".
        self.assertEqual([m["model"] for m in free_cost],
                         ["free-reliable", "free-fast-flaky"])
        self.assertEqual(free_cost[0]["rank"], 1)

        by_correctness = benchmark.summarize_results(
            self._rows(), rank_by="correctness")
        paid_corr = [m for m in by_correctness if m["tier"] == "paid"]
        self.assertEqual(paid_corr[-1]["model"], "flaky")
        self.assertEqual(paid_corr[-1]["ranks"]["correctness"], 3)

        by_speed = benchmark.summarize_results(self._rows(), rank_by="speed")
        paid_speed = [m for m in by_speed if m["tier"] == "paid"]
        free_speed = [m for m in by_speed if m["tier"] == "free"]
        self.assertEqual([m["model"] for m in paid_speed],
                         ["fast-expensive", "cheap", "flaky"])
        self.assertEqual([m["model"] for m in free_speed],
                         ["free-fast-flaky", "free-reliable"])

    def test_custom_weights_and_ties_are_deterministic(self):
        summary = benchmark.summarize_results(
            self._rows(),
            weights={"cost": 0.0, "correctness": 1.0, "speed": 0.0})
        by_model = {m["model"]: m for m in summary}
        self.assertEqual(by_model["flaky"]["overall_score"], 50.0)
        self.assertEqual(by_model["flaky"]["ranks"]["overall"], 3)
        self.assertEqual(benchmark.normalize_weights(
            {"cost": 2, "correctness": 1, "speed": 1}),
            {"cost": 0.5, "correctness": 0.25, "speed": 0.25})
        parsed = benchmark.parse_weights(
            "cost=0.6,correctness=0.3,speed=0.1")
        self.assertEqual(parsed,
                         {"cost": 0.6, "correctness": 0.3, "speed": 0.1})
        self.assertEqual(
            benchmark.free_weights_for({"cost": 1.0, "correctness": 0.0, "speed": 0.0}),
            {"cost": 0.0, "correctness": 1.0, "speed": 0.0})
        for bad in (
            "cost=-1,speed=1",
            "nope=1",
            "cost=inf,correctness=1,speed=1",
            "cost=nan,correctness=1,speed=1",
        ):
            with self.assertRaises(ValueError):
                benchmark.parse_weights(bad)

    def test_empty_cost_dict_is_not_treated_as_free(self):
        import pricing
        import usage as usage_mod

        self.assertEqual(pricing.rates_from_cost({}), (None, False))
        rates, tiered = pricing.rates_from_cost({"input": 0, "output": 0})
        self.assertEqual(rates["input"], 0.0)
        self.assertFalse(tiered)
        self.assertEqual(pricing.plan_for("opencode/free-m", rates), "free")
        self.assertEqual(
            pricing.plan_for("opencode-go/m", {"input": 1.0, "output": 2.0}),
            "opencode-go",
        )
        self.assertEqual(
            pricing.plan_for("deepseek/m", {"input": 1.0, "output": 2.0}),
            "metered",
        )
        extracted = usage_mod.extract_session_tokens({
            "tokens": {"input": 120, "output": 30, "reasoning": 10,
                       "cache": {"read": 50, "write": 5}},
            "cost": 0.1234567,
        })
        self.assertEqual(extracted["input_tokens"], 120)
        self.assertEqual(extracted["output_tokens"], 30)
        self.assertEqual(extracted["reasoning_tokens"], 10)
        self.assertEqual(extracted["cache_read_tokens"], 50)
        self.assertEqual(extracted["cache_write_tokens"], 5)
        self.assertAlmostEqual(extracted["cost_usd"], 0.1234567)

    def test_missing_cost_row_uses_known_count_and_nonempty_plan(self):
        rows = [
            self._row("m", trial=1, status="error", success=False,
                      cost=None, plan=""),
            self._row("m", trial=2, cost=2.0, plan="metered"),
        ]
        summary = benchmark.summarize_results(rows)
        self.assertEqual(summary[0]["plan"], "metered")
        self.assertEqual(summary[0]["avg_cost_usd"], 2.0)

    def test_no_successes_gets_zero_scores_and_ranks_last(self):
        rows = [
            self._row("winner", cost=1.0, agent_ms=1000),
            self._row("broken", status="rejected", success=False,
                      cost=0.0, agent_ms=1000),
        ]
        summary = benchmark.summarize_results(rows)
        broken = {m["model"]: m for m in summary}["broken"]
        self.assertEqual(broken["cost_score"], 0.0)
        self.assertEqual(broken["correctness_score"], 0.0)
        self.assertEqual(broken["speed_score"], 0.0)
        self.assertEqual(broken["overall_score"], 0.0)
        self.assertEqual(summary[-1]["model"], "broken")


class BenchmarkIntegrationTest(BenchmarkTestBase):
    def _success_script(self):
        def script(client, sid, n, text):
            d = client.dirs[sid]
            (d / "X.kt").write_text("two\n", encoding="utf-8")
            (d / ".foreman-test").write_text("com.example.Test\n",
                                             encoding="utf-8")
            self.bump_quota(client)
            client.fake.turn(sid)
        return script

    def test_parked_trial_captures_uncommitted_worktree_diff(self):
        save_queue("R", [task("t1")])

        def script(client, sid, n, text):
            d = client.dirs[sid]
            (d / "X.kt").write_text("partial\n", encoding="utf-8")
            client.fake.ask(sid, "Which layout should win?")

        report = self.run_bench(script)
        row = report["results"][0]
        self.assertEqual(row["status"], "parked")
        self.assertEqual(row["files_changed"], ("X.kt",))
        self.assertTrue(row["diff_stat"])
        patch = Path(row["patch_path"]).read_text(encoding="utf-8")
        self.assertIn("-one", patch)
        self.assertIn("+partial", patch)

    def test_successful_models_run_on_isolated_worktrees_and_price_tokens(self):
        save_queue("R", [task("t1")])
        report = self.run_bench(
            self._success_script(),
            models=("deepseek/deepseek-v4.1-flash",
                    "opencode-go/deepseek-v4.1-flash"),
        )
        self.assertEqual(len(report["results"]), 2)
        for row in report["results"]:
            self.assertEqual(row["status"], "done")
            self.assertTrue(row["success"])
            self.assertEqual(row["attempts"], 1)
            self.assertEqual(row["input_tokens"], 1000)
            self.assertEqual(row["output_tokens"], 100)
            self.assertEqual(row["cache_read_tokens"], 400)
            self.assertAlmostEqual(row["recorded_cost_usd"], 0.5)
            expected = (1000 * 0.15 + 100 * 0.6 + 400 * 0.003) / 1_000_000
            self.assertAlmostEqual(row["estimated_cost_usd"], expected,
                                   places=6)
            if row["plan"] == "opencode-go":
                self.assertEqual(row["quota_delta"],
                                 {"rolling": 4.0, "weekly": 3.0, "monthly": 2.0})
            else:
                self.assertEqual(row["quota_delta"], {})
            self.assertTrue(row["diff_stat"])
            self.assertTrue(Path(row["patch_path"]).is_file())
            self.assertTrue(row["session_id"])
            self.assertIn("Fix the thing",
                          " ".join(self.fake.prompts(row["session_id"])))
        by_model = {m["model"]: m for m in report["summary"]}
        self.assertEqual(by_model["deepseek/deepseek-v4.1-flash"]["plan"],
                         "metered")
        self.assertEqual(
            by_model["opencode-go/deepseek-v4.1-flash"]["plan"],
            "opencode-go")
        for m in report["summary"]:
            self.assertEqual(m["successes"], 1)
            self.assertEqual(m["rejected"], 0)
            self.assertEqual(m["failed"], 0)
            self.assertIsNotNone(m["cost_per_success_usd"])
            if m["plan"] == "opencode-go":
                self.assertEqual(m["quota_per_success"],
                                 {"rolling": 4.0, "weekly": 3.0, "monthly": 2.0})
            else:
                self.assertEqual(m["quota_per_success"], {})
        # Worktrees were cleaned up and the source repo was never touched.
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual((self.repo / "X.kt").read_text(encoding="utf-8"),
                         "one\n")
        self.assertEqual(git(self.repo, "branch", "--list",
                             "foreman/work").strip(), "")
        worktrees = benchmark.BENCH_DIR / report["id"] / "worktrees"
        self.assertFalse(worktrees.exists() and any(worktrees.iterdir()))
        result_path = Path(report["out_path"])
        self.assertTrue(result_path.is_file())
        saved = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["results"]), 2)

    def test_retry_feedback_adds_attempts_and_usage_to_the_failure_cost(self):
        save_queue("R", [task("t1")])

        def script(client, sid, n, text):
            d = client.dirs[sid]
            if n == 1:
                # First turn produces nothing; the proof fails and prompts back.
                client.fake.turn(sid)
                return
            (d / "X.kt").write_text("two\n", encoding="utf-8")
            (d / ".foreman-test").write_text("com.example.Test\n",
                                             encoding="utf-8")
            client.fake.turn(sid)

        report = self.run_bench(script, max_attempts=3)
        row = report["results"][0]
        self.assertTrue(row["success"])
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(row["input_tokens"], 2000)
        expected = 2 * (1000 * 0.15 + 100 * 0.6 + 400 * 0.003) / 1_000_000
        self.assertAlmostEqual(row["estimated_cost_usd"], expected, places=6)

    def test_already_fixed_is_rejected_and_not_a_success(self):
        save_queue("R", [task("t1")])

        def script(client, sid, n, text):
            d = client.dirs[sid]
            (d / ".foreman-test").write_text("ALREADY FIXED\n",
                                             encoding="utf-8")
            client.fake.turn(sid)

        report = self.run_bench(script)
        row = report["results"][0]
        self.assertEqual(row["status"], "rejected")
        self.assertFalse(row["success"])
        summary = report["summary"][0]
        self.assertEqual(summary["rejected"], 1)
        self.assertEqual(summary["successes"], 0)
        self.assertEqual(summary["success_rate"], 0.0)
        self.assertIsNone(summary["cost_per_success_usd"])
        self.assertEqual(report["results"][0]["attempts"], 1)

    def test_three_failed_attempts_cost_three_turns_and_count_as_failure(self):
        save_queue("R", [task("t1")])

        def script(client, sid, n, text):
            # Every turn leaves the tree untouched, so each proof fails.
            client.fake.turn(sid)

        report = self.run_bench(script, max_attempts=3)
        row = report["results"][0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 3)
        self.assertEqual(row["input_tokens"], 3000)
        summary = report["summary"][0]
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["successes"], 0)
        self.assertIsNone(summary["cost_per_success_usd"])
        self.assertGreater(summary["estimated_cost_usd"], 0)

    def test_a_parked_question_is_a_failed_outcome_not_a_hang(self):
        save_queue("R", [task("t1")])

        def script(client, sid, n, text):
            client.fake.ask(sid, "Which layout should win?")

        report = self.run_bench(script)
        row = report["results"][0]
        self.assertEqual(row["status"], "parked")
        self.assertFalse(row["success"])
        self.assertIn("Which layout", row["note"])
        self.assertEqual(report["summary"][0]["parked"], 1)
        self.assertTrue(self.fake.interrupted(row["session_id"]))

    def test_plan_tasks_use_the_full_suite_gate_path(self):
        save_queue("R", [task("plan:p1", rule_id="plan-task",
                              summary="Add the feature")])

        def script(client, sid, n, text):
            d = client.dirs[sid]
            (d / "X.kt").write_text("two\n", encoding="utf-8")
            client.fake.turn(sid)

        report = self.run_bench(script, task_ids=("plan:p1",))
        row = report["results"][0]
        self.assertEqual(row["status"], "done", row["note"])
        self.assertTrue(row["success"])
        self.assertIsNone(row["proof_ok"])
        self.assertTrue(row["gate_ok"])
        self.assertEqual(row["attempts"], 1)

    def test_keep_worktrees_leaves_the_trial_tree_for_inspection(self):
        save_queue("R", [task("t1")])
        report = self.run_bench(self._success_script(), keep_worktrees=True)
        worktrees = benchmark.BENCH_DIR / report["id"] / "worktrees"
        self.assertTrue(worktrees.is_dir())
        entries = list(worktrees.iterdir())
        self.assertEqual(len(entries), 1)
        self.assertEqual((entries[0] / "X.kt").read_text(encoding="utf-8"),
                         "two\n")

    def test_report_formats_cost_per_success_plan_and_quota(self):
        save_queue("R", [task("t1")])
        report = self.run_bench(self._success_script())
        text = benchmark.format_report(report)
        self.assertIn("deepseek/deepseek-v4.1-flash", text)
        self.assertIn("metered", text)
        self.assertIn("1/1", text)
        self.assertIn("Paid models", text)
        self.assertIn("Tasks", text)
        self.assertIn("OK(1)", text)
        self.assertIn("quota", text.lower())

    def test_report_renders_separate_free_table(self):
        rows = [
            benchmark.TrialResult(
                run_id="b", model="a/paid", plan="metered",
                task_id="t1", task_source="review", trial=1,
                status="done", success=True, attempts=1, note="",
                session_id="s1", agent_ms=1000, total_ms=1100,
                input_tokens=10, output_tokens=10, reasoning_tokens=0,
                cache_read_tokens=0, cache_write_tokens=0,
                recorded_cost_usd=0.0, estimated_cost_usd=0.01,
                rate_known=True, proof_ok=True, gate_ok=True,
                files_changed=("X.kt",), quota_before={}, quota_after={},
                quota_delta={},
            ),
            benchmark.TrialResult(
                run_id="b", model="a/free", plan="free",
                task_id="t1", task_source="review", trial=1,
                status="failed", success=False, attempts=3, note="",
                session_id="s2", agent_ms=2000, total_ms=2100,
                input_tokens=10, output_tokens=10, reasoning_tokens=0,
                cache_read_tokens=0, cache_write_tokens=0,
                recorded_cost_usd=0.0, estimated_cost_usd=0.0,
                rate_known=True, proof_ok=False, gate_ok=None,
                files_changed=(), quota_before={}, quota_after={},
                quota_delta={},
            ),
        ]
        summary = benchmark.summarize_results(rows)
        report = {
            "id": "b", "repo": "R", "base_sha": "abc12345",
            "tasks": ["t1"], "models": ["a/paid", "a/free"],
            "trials_per_task": 1, "results": [], "summary": summary,
        }
        text = benchmark.format_report(report)
        self.assertIn("Paid models", text)
        self.assertIn("Free models", text)
        self.assertLess(text.index("Paid models"), text.index("Free models"))

    def test_duplicate_models_are_rejected(self):
        save_queue("R", [task("t1")])
        with self.assertRaises(ValueError):
            self.run_bench(
                self._success_script(),
                models=("deepseek/deepseek-v4.1-flash",
                        "deepseek/deepseek-v4.1-flash"),
            )

    def test_gitignored_local_properties_is_copied_to_worktree(self):
        (self.repo / ".gitignore").write_text("local.properties\n",
                                              encoding="utf-8")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-qm", "ignore local.properties")
        (self.repo / "local.properties").write_text("sdk.dir=/sdk\n",
                                                    encoding="utf-8")
        dest = self.tmp / "wt"
        sha = benchmark.resolve_base(self.repo, "HEAD")
        benchmark.make_worktree(self.repo, dest, sha)
        try:
            self.assertEqual(
                (dest / "local.properties").read_text(encoding="utf-8"),
                "sdk.dir=/sdk\n")
            self.assertEqual(git(dest, "status", "--porcelain"), "")
        finally:
            benchmark.remove_worktree(self.repo, dest)

    def test_multi_attempt_retry_reports_cumulative_files_changed(self):
        save_queue("R", [task("plan:p1", rule_id="plan-task",
                              summary="Two edits")])

        calls = {"gate": 0}

        def flaky_gate_run(cmd, path):
            if ":app:lintDebug" in cmd:
                calls["gate"] += 1
                ok = calls["gate"] >= 2
                return Step(command=" ".join(cmd), exit_code=0 if ok else 1,
                            stdout="", stderr="", test_count=None, failures=None)
            return self.fake_run(cmd, path)

        def script(client, sid, n, text):
            d = client.dirs[sid]
            if n == 1:
                (d / "X.kt").write_text("two\n", encoding="utf-8")
            else:
                (d / "Y.kt").write_text("extra\n", encoding="utf-8")
            client.fake.turn(sid)

        client = ScriptedClient(self.real_client, self.fake, script)
        report = benchmark.run_benchmark(
            repo="R", repo_path=self.repo,
            model_values=["deepseek/deepseek-v4.1-flash"],
            task_ids=["plan:p1"], trials=1, base_ref="HEAD",
            client=client, run=flaky_gate_run,
            max_attempts=3,
            poll_interval_s=0.001, turn_timeout_s=5.0,
        )
        row = report["results"][0]
        self.assertTrue(row["success"])
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(set(row["files_changed"]), {"X.kt", "Y.kt"})

    def test_progress_and_incremental_checkpointing(self):
        save_queue("R", [task("t1"), task("t2")])
        out_path = self.tmp / "out.json"
        seen_lines: list[str] = []
        seen_counts: list[int] = []

        def on_progress(line: str):
            seen_lines.append(line)
            snap = json.loads(out_path.read_text(encoding="utf-8"))
            seen_counts.append(len(snap["results"]))
            self.assertEqual(snap["status"], "running")

        client = ScriptedClient(self.real_client, self.fake,
                                self._success_script())
        report = benchmark.run_benchmark(
            repo="R", repo_path=self.repo,
            model_values=["deepseek/deepseek-v4.1-flash"],
            task_ids=["t1", "t2"], trials=1, base_ref="HEAD",
            client=client, run=self.fake_run, out_path=out_path,
            on_progress=on_progress,
            poll_interval_s=0.001, turn_timeout_s=5.0,
        )
        self.assertEqual(seen_counts, [1, 2])
        self.assertEqual(len(seen_lines), 2)
        self.assertEqual(report["status"], "completed")

    def test_suite_runs_multi_repo_pinned_commits_and_frozen_brief(self):
        # Advance self.repo with a second commit, and create a second repo R2.
        sha1 = benchmark.resolve_base(self.repo, "HEAD")
        (self.repo / "X.kt").write_text("later\n", encoding="utf-8")
        git(self.repo, "add", "X.kt")
        git(self.repo, "commit", "-qm", "move head forward")

        repo2 = self.tmp / "R2"
        repo2.mkdir()
        git(repo2, "init", "-q", "-b", "work")
        git(repo2, "config", "user.email", "t@t")
        git(repo2, "config", "user.name", "t")
        (repo2 / "X.kt").write_text("one\n", encoding="utf-8")
        git(repo2, "add", "X.kt")
        git(repo2, "commit", "-qm", "init r2")
        sha2 = benchmark.resolve_base(repo2, "HEAD")

        suite_path = self.tmp / "my_suite.json"
        suite_path.write_text(json.dumps({
            "name": "my-suite",
            "version": 1,
            "cases": [
                {
                    "id": "r1-case",
                    "repo": "R",
                    "base_sha": sha1,
                    "category": "logic",
                    "difficulty": "easy",
                    "task": benchmark.task_to_dict(task("R:proposal:1", repo="R")),
                    "brief_template": "FROZEN BRIEF FOR {{REPO_ROOT}}",
                },
                {
                    "id": "r2-case",
                    "repo": "R2",
                    "base_sha": sha2,
                    "category": "ui",
                    "difficulty": "hard",
                    "task": benchmark.task_to_dict(task("R2:proposal:2", repo="R2")),
                    "brief_template": "SECOND BRIEF FOR {{REPO_ROOT}}",
                },
            ],
        }), encoding="utf-8")

        seen_initial_content: dict[str, str] = {}

        def script(client, sid, n, text):
            d = client.dirs[sid]
            seen_initial_content[sid] = (d / "X.kt").read_text(encoding="utf-8")
            (d / "X.kt").write_text("two\n", encoding="utf-8")
            (d / ".foreman-test").write_text("com.example.Test\n",
                                             encoding="utf-8")
            client.fake.turn(sid)

        client = ScriptedClient(self.real_client, self.fake, script)
        report = benchmark.run_benchmark(
            suite=suite_path,
            repo_paths={"R": self.repo, "R2": repo2},
            model_values=["deepseek/deepseek-v4.1-flash"],
            client=client, run=self.fake_run,
            poll_interval_s=0.001, turn_timeout_s=5.0,
        )
        self.assertEqual(report["suite"], "my-suite")
        self.assertEqual(len(report["suite_sha256"]), 64)
        self.assertEqual(report["repo"], "multi")
        self.assertEqual(report["tasks"], ["r1-case", "r2-case"])
        self.assertEqual(len(report["results"]), 2)
        for row in report["results"]:
            self.assertTrue(row["success"])
            # Verified R checked out sha1 ("one\n"), not moved HEAD ("later\n").
            self.assertEqual(seen_initial_content[row["session_id"]], "one\n")
            prompt0 = self.fake.prompts(row["session_id"])[0]
            self.assertNotIn("{{REPO_ROOT}}", prompt0)
            if row["case_id"] == "r1-case":
                self.assertIn("FROZEN BRIEF FOR ", prompt0)
            else:
                self.assertIn("SECOND BRIEF FOR ", prompt0)
        text = benchmark.format_report(report)
        self.assertIn("suite my-suite", text)
        self.assertIn("r1-case", text)
        self.assertIn("r2-case", text)

        # Filtering by case id or repo works; combining suite + base_ref fails.
        with self.assertRaises(ValueError):
            benchmark.run_benchmark(
                suite=suite_path, base_ref="HEAD",
                repo_paths={"R": self.repo, "R2": repo2},
                model_values=["deepseek/deepseek-v4.1-flash"],
                client=client, run=self.fake_run,
            )

    def test_bundled_default_and_full_suites_load_cleanly(self):
        meta, cases, digest = benchmark.load_suite("default")
        self.assertEqual(meta["name"], "default")
        self.assertEqual(len(cases), 3)
        self.assertEqual(len(digest), 64)
        self.assertEqual({c.difficulty for c in cases}, {"easy", "medium", "hard"})
        self.assertEqual(len({c.repo for c in cases}), 3)
        for c in cases:
            self.assertEqual(len(c.base_sha), 40)
            self.assertIn("{{REPO_ROOT}}", c.brief_template)

        fmeta, fcases, _ = benchmark.load_suite("full")
        self.assertEqual(fmeta["name"], "full")
        self.assertEqual(len(fcases), 6)

    def test_max_attempts_defaults_to_one(self):
        save_queue("R", [task("t1")])
        report = self.run_bench(lambda client, sid, n, text: client.fake.turn(sid))
        row = report["results"][0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 1)

    def test_max_cost_stops_before_next_trial(self):
        save_queue("R", [task("t1"), task("t2"), task("t3")])
        # FakeOpenCode records $0.50 per turn; cap at $0.75 should stop after 2 trials ($1.00 >= $0.75).
        report = self.run_bench(
            self._success_script(),
            task_ids=("t1", "t2", "t3"),
            max_cost_usd=0.75,
        )
        self.assertEqual(report["status"], "stopped")
        self.assertIn("max-cost cap", report["stop_reason"])
        self.assertEqual(len(report["results"]), 2)
        self.assertIn("stopped early", benchmark.format_report(report))

    def test_quota_and_billing_errors_are_classified_and_402_aborts(self):
        import model_pool
        import session_runner
        from session_runner import PollResult
        save_queue("R", [task("t1"), task("t2")])

        self.assertTrue(model_pool.is_quota_error("provider.quota: 429: rate limit"))
        self.assertFalse(model_pool.is_billing_error("provider.quota: 429: rate limit"))
        self.assertTrue(model_pool.is_billing_error("402: Your prepayment credits are depleted."))
        self.assertEqual(
            model_pool.classify_error("402: Your prepayment credits are depleted."),
            "billing",
        )

        noop = lambda client, sid, n, text: None
        p429 = PollResult(state="failed", outcome="failed",
                          error_note="session failed: provider.quota: 429: rate limit")
        with patch.object(session_runner, "poll_session", return_value=p429):
            r429 = self.run_bench(noop, task_ids=("t1",))
        self.assertEqual(r429["results"][0]["status"], "error")
        self.assertIn("429", r429["results"][0]["note"])
        self.assertEqual(r429["status"], "completed")

        p402 = PollResult(
            state="failed", outcome="failed",
            error_note="session failed: provider.quota: 402: Your prepayment credits are depleted.",
        )
        with patch.object(session_runner, "poll_session", return_value=p402):
            r402 = self.run_bench(noop, task_ids=("t1", "t2"))
        self.assertEqual(len(r402["results"]), 1)
        self.assertEqual(r402["results"][0]["status"], "error")
        self.assertEqual(r402["status"], "stopped")
        self.assertIn("billing", r402["stop_reason"])

    def test_tier2a_slop_blocker_fails_proof_trial_and_retries_with_feedback(self):
        save_queue("R", [task("t1")])
        slop_code = "fun f() { try { work() } catch (e: Exception) {} }\n"
        clean_code = "fun f() { try { work() } catch (e: Exception) { log(e) } }\n"

        def slop_run(cmd, path):
            content = (Path(path) / "X.kt").read_text(encoding="utf-8")
            if "--tests" in cmd:
                red = content == "one\n"
                return Step(command=" ".join(cmd), exit_code=1 if red else 0,
                            stdout="", stderr="", test_count=4, failures=1 if red else 0)
            if ":app:testDebugUnitTest" in cmd:
                return Step(command=" ".join(cmd), exit_code=0, stdout="",
                            stderr="", test_count=4, failures=0)
            return Step(command=" ".join(cmd), exit_code=0, stdout="",
                        stderr="", test_count=None, failures=None)

        def always_slop(client, sid, n, text):
            d = client.dirs[sid]
            (d / "X.kt").write_text(slop_code, encoding="utf-8")
            (d / ".foreman-test").write_text("com.example.Test\n", encoding="utf-8")
            client.fake.turn(sid)

        client1 = ScriptedClient(self.real_client, self.fake, always_slop)
        with patch.object(benchmark, "run_gate", wraps=benchmark.run_gate) as spy_gate1:
            rep1 = benchmark.run_benchmark(
                repo="R", repo_path=self.repo,
                model_values=["deepseek/deepseek-v4.1-flash"],
                task_ids=["t1"], trials=1, base_ref="HEAD",
                client=client1, run=slop_run, max_attempts=1,
                poll_interval_s=0.001, turn_timeout_s=5.0,
            )
        self.assertEqual(spy_gate1.call_count, 0)
        row1 = rep1["results"][0]
        self.assertEqual(row1["status"], "failed")
        self.assertFalse(row1["success"])
        self.assertTrue(row1["proof_ok"])
        self.assertFalse(row1["gate_ok"])
        self.assertIn("slop", row1["note"].lower())
        self.assertIn("swallowed-exception", row1["note"])

        def fix_on_retry(client, sid, n, text):
            d = client.dirs[sid]
            if n == 1:
                (d / "X.kt").write_text(slop_code, encoding="utf-8")
            else:
                self.assertIn("swallowed-exception", text)
                (d / "X.kt").write_text(clean_code, encoding="utf-8")
            (d / ".foreman-test").write_text("com.example.Test\n", encoding="utf-8")
            client.fake.turn(sid)

        client2 = ScriptedClient(self.real_client, self.fake, fix_on_retry)
        with patch.object(benchmark, "run_gate", wraps=benchmark.run_gate) as spy_gate2:
            rep2 = benchmark.run_benchmark(
                repo="R", repo_path=self.repo,
                model_values=["deepseek/deepseek-v4.1-flash"],
                task_ids=["t1"], trials=1, base_ref="HEAD",
                client=client2, run=slop_run, max_attempts=2,
                poll_interval_s=0.001, turn_timeout_s=5.0,
            )
        self.assertEqual(spy_gate2.call_count, 1)
        row2 = rep2["results"][0]
        self.assertEqual(row2["status"], "done", row2["note"])
        self.assertTrue(row2["success"])
        self.assertEqual(row2["attempts"], 2)

    def test_tier2a_slop_blocker_fails_plan_gate_trial(self):
        save_queue("R", [task("plan:p1", rule_id="plan-task", summary="Add helper")])

        def script(client, sid, n, text):
            d = client.dirs[sid]
            (d / "X.kt").write_text(
                "fun f() { try { work() } catch (e: Exception) {} }\n",
                encoding="utf-8",
            )
            client.fake.turn(sid)

        with patch.object(benchmark, "run_gate", wraps=benchmark.run_gate) as spy_gate:
            report = self.run_bench(script, task_ids=("plan:p1",))
        self.assertEqual(spy_gate.call_count, 0)
        row = report["results"][0]
        self.assertEqual(row["status"], "failed")
        self.assertFalse(row["success"])
        self.assertFalse(row["gate_ok"])
        self.assertIn("slop", row["note"].lower())
        self.assertIn("swallowed-exception", row["note"])

    def test_tier2a_kotlin_ast_lint_blocker_and_unavailable_detekt(self):
        import kotlin_ast_lint
        from slop_lint import SlopFinding

        save_queue("R", [task("t1")])
        blocked = kotlin_ast_lint.AstLintReport(
            available=True, passed=False,
            findings=(SlopFinding(
                rule_id="detekt:EmptyCatchBlock", severity="blocker",
                file="X.kt", line=1, summary="empty catch block",
            ),),
            summary="1 detekt AST blocker(s): [detekt:EmptyCatchBlock] X.kt:1",
        )
        with patch.object(kotlin_ast_lint, "check_files", return_value=blocked):
            rep_fail = self.run_bench(self._success_script())
        row_fail = rep_fail["results"][0]
        self.assertEqual(row_fail["status"], "failed")
        self.assertFalse(row_fail["success"])
        self.assertIn("detekt", row_fail["note"].lower())

        unavailable = kotlin_ast_lint.AstLintReport(
            available=False, passed=True, findings=(),
            summary="detekt unavailable",
        )
        with patch.object(kotlin_ast_lint, "check_files", return_value=unavailable):
            rep_ok = self.run_bench(self._success_script())
        row_ok = rep_ok["results"][0]
        self.assertEqual(row_ok["status"], "done", row_ok["note"])
        self.assertTrue(row_ok["success"])

    def test_benchmark_uses_public_dispatch_and_session_runner_apis(self):
        import ast
        import dispatch
        import session_runner

        for fn_name in (
            "plan_gate_only",
            "plan_feedback",
            "restore_worktree",
            "scope_for_task",
            "build_feedback",
        ):
            self.assertTrue(callable(getattr(dispatch, fn_name)), fn_name)

        src = Path(benchmark.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        private_dispatch_calls = [
            node.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "dispatch"
            and node.attr.startswith("_")
        ]
        self.assertEqual(private_dispatch_calls, [])

        local_dups = [
            node.name
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef)
            and node.name in ("_is_billing_error", "_is_quota_error", "_rates_from_cost")
        ]
        self.assertEqual(local_dups, [])

        save_queue("R", [task("t1")])
        with patch.object(
            session_runner, "wait_for_turn", wraps=session_runner.wait_for_turn,
        ) as spy_wait:
            report = self.run_bench(self._success_script())
        self.assertEqual(report["results"][0]["status"], "done")
        self.assertGreaterEqual(spy_wait.call_count, 1)

    def test_startup_prunes_orphaned_benchmark_worktrees_and_preserves_kept(self):
        import shutil
        save_queue("R", [task("t1")])
        sha = benchmark.resolve_base(self.repo, "HEAD")

        orphan_wt = benchmark.BENCH_DIR / "bench-old-orphan" / "worktrees" / "001-stale"
        benchmark.make_worktree(self.repo, orphan_wt, sha)

        corrupt_run = benchmark.BENCH_DIR / "bench-corrupt"
        corrupt_wt = corrupt_run / "worktrees" / "001-corrupt"
        benchmark.make_worktree(self.repo, corrupt_wt, sha)
        (corrupt_run / "result.json").write_text("{broken", encoding="utf-8")

        deleted_wt = benchmark.BENCH_DIR / "bench-old-deleted" / "worktrees" / "001-gone"
        benchmark.make_worktree(self.repo, deleted_wt, sha)
        shutil.rmtree(deleted_wt)

        kept_run = benchmark.BENCH_DIR / "bench-kept"
        kept_wt = kept_run / "worktrees" / "001-kept"
        benchmark.make_worktree(self.repo, kept_wt, sha)
        (kept_run / "result.json").write_text(
            json.dumps({"id": "bench-kept", "status": "completed", "keep_worktrees": True}),
            encoding="utf-8",
        )

        report = self.run_bench(self._success_script())
        self.assertEqual(report["results"][0]["status"], "done")
        self.assertFalse(orphan_wt.exists())
        self.assertFalse(corrupt_wt.exists())
        self.assertTrue(kept_wt.exists())

        wt_list = git(self.repo, "worktree", "list")
        self.assertNotIn("bench-old-orphan", wt_list)
        self.assertNotIn("bench-corrupt", wt_list)
        self.assertNotIn("bench-old-deleted", wt_list)
        self.assertIn("bench-kept", wt_list)

    def test_prune_orphan_worktrees_preserves_running_and_locked_concurrent_runs(self):
        import fcntl
        save_queue("R", [task("t1")])
        sha = benchmark.resolve_base(self.repo, "HEAD")

        running_run = benchmark.BENCH_DIR / "bench-live-status"
        running_wt = running_run / "worktrees" / "001-live"
        benchmark.make_worktree(self.repo, running_wt, sha)
        (running_run / "result.json").write_text(
            json.dumps({"id": "bench-live-status", "status": "running", "keep_worktrees": False}),
            encoding="utf-8",
        )

        locked_run = benchmark.BENCH_DIR / "bench-live-lock"
        locked_wt = locked_run / "worktrees" / "001-locked"
        benchmark.make_worktree(self.repo, locked_wt, sha)
        lock_file = locked_run / ".lock"
        with lock_file.open("a+b") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                removed = benchmark.prune_orphan_worktrees([self.repo], bench_dir=benchmark.BENCH_DIR)
                self.assertEqual(removed, 0)
                self.assertTrue(running_wt.exists())
                self.assertTrue(locked_wt.exists())

                seen_at_prune: list[dict] = []
                orig_prune = benchmark.prune_orphan_worktrees

                def spy_prune(repo_paths, bench_dir=None):
                    for run_dir in Path(bench_dir).iterdir():
                        if run_dir.name in ("bench-live-status", "bench-live-lock"):
                            continue
                        rf = run_dir / "result.json"
                        if rf.is_file():
                            seen_at_prune.append(json.loads(rf.read_text(encoding="utf-8")))
                    return orig_prune(repo_paths, bench_dir=bench_dir)

                concurrent_state: dict[str, object] = {}

                def script_checks_concurrent_prune(client, sid, n, text):
                    d = client.dirs[sid]
                    concurrent_removed = orig_prune(
                        [self.repo], bench_dir=benchmark.BENCH_DIR)
                    concurrent_state["removed"] = concurrent_removed
                    concurrent_state["wt_exists"] = d.exists()
                    (d / "X.kt").write_text("two\n", encoding="utf-8")
                    (d / ".foreman-test").write_text("com.example.Test\n", encoding="utf-8")
                    client.fake.turn(sid)

                with patch.object(benchmark, "prune_orphan_worktrees", side_effect=spy_prune):
                    report = self.run_bench(script_checks_concurrent_prune, keep_worktrees=True)
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

        self.assertEqual(report["results"][0]["status"], "done")
        self.assertEqual(len(seen_at_prune), 1)
        self.assertEqual(seen_at_prune[0]["status"], "running")
        self.assertTrue(seen_at_prune[0]["keep_worktrees"])
        self.assertEqual(concurrent_state["removed"], 0)
        self.assertTrue(concurrent_state["wt_exists"])
        self.assertTrue(running_wt.exists())
        self.assertTrue(locked_wt.exists())
        # Once unlocked, bench-live-lock (with no running status) can be pruned.
        removed_after_unlock = benchmark.prune_orphan_worktrees(
            [self.repo], bench_dir=benchmark.BENCH_DIR)
        self.assertEqual(removed_after_unlock, 1)
        self.assertFalse(locked_wt.exists())
        self.assertTrue(running_wt.exists())

    def test_cli_splits_models_and_tasks_and_prints_the_report(self):
        import foreman

        seen = {}
        fake_report = {
            "id": "bench-x", "repo": "R", "base_sha": "abcdef123456",
            "tasks": ["t1"], "trials_per_task": 2, "models": ["a/b", "c/d"],
            "results": [], "summary": [], "out_path": "/tmp/bench-x.json",
        }

        def fake_run(**kwargs):
            seen.update(kwargs)
            return fake_report

        with patch.object(benchmark, "run_benchmark", side_effect=fake_run), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            rc = foreman.main([
                "benchmark", "--repo", "R",
                "--models", "a/b,c/d", "--tasks", "t1",
                "--trials", "2", "--turn-timeout", "30",
                "--weights", "cost=0.6,correctness=0.3,speed=0.1",
                "--rank-by", "cost",
            ])
        self.assertEqual(rc, 0)
        self.assertEqual(seen["model_values"], ["a/b", "c/d"])
        self.assertEqual(seen["task_ids"], ["t1"])
        self.assertEqual(seen["trials"], 2)
        self.assertEqual(seen["turn_timeout_s"], 30.0)
        self.assertEqual(seen["weights"],
                         {"cost": 0.6, "correctness": 0.3, "speed": 0.1})
        self.assertEqual(seen["rank_by"], "cost")
        self.assertIn("Benchmark bench-x", out.getvalue())
        self.assertIn("/tmp/bench-x.json", out.getvalue())

    def test_cli_reports_a_benchmark_error_cleanly(self):
        import foreman

        with patch.object(benchmark, "run_benchmark",
                          side_effect=ValueError("no matching tasks")), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            rc = foreman.main([
                "benchmark", "--repo", "R", "--models", "a/b",
            ])
        self.assertEqual(rc, 1)
        self.assertIn("no matching tasks", err.getvalue())


if __name__ == "__main__":
    unittest.main()
