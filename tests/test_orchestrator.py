"""Unit tests for orchestrator.py and server.py host-binding."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import appstate
import autopilot
import critique
import critique_review
import harness
import orchestrator
import probe
import proposals
import registry
import server
from fake_opencode import FakeOpenCode
from opencode_client import Client, ServiceInfo


class OrchestratorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._root = appstate.FOREMAN_ROOT
        appstate.FOREMAN_ROOT = self.tmp
        self._runs = appstate.RUNS_DIR
        appstate.RUNS_DIR = self.tmp / "runs"
        self._cfg = registry.CONFIG_PATH
        registry.CONFIG_PATH = self.tmp / "foreman.json"
        self._ap = autopilot.AUTOPILOT_STATE_PATH
        autopilot.AUTOPILOT_STATE_PATH = self.tmp / "autopilot_state.json"
        self._cdir = critique.CRITIQUE_DIR
        critique.CRITIQUE_DIR = self.tmp / "critiques"
        self._crdir = critique_review.CRITIQUE_REVIEWS_DIR
        critique_review.CRITIQUE_REVIEWS_DIR = self.tmp / "critique_reviews"
        self._pdir = proposals.PROPOSALS_DIR
        proposals.PROPOSALS_DIR = self.tmp / "proposals"
        self._prdir = probe.PROBES_DIR
        probe.PROBES_DIR = self.tmp / "probes"

        self.app_dir = self.tmp / "Clock"
        self.app_dir.mkdir()
        registry.CONFIG_PATH.write_text(json.dumps({
            "apps": {
                "Clock": {"path": str(self.app_dir), "package": "com.crowleysimon.clock"},
            },
            "autopilot": {"enabled": False},
        }), encoding="utf-8")

    def tearDown(self):
        appstate.FOREMAN_ROOT = self._root
        appstate.RUNS_DIR = self._runs
        registry.CONFIG_PATH = self._cfg
        autopilot.AUTOPILOT_STATE_PATH = self._ap
        critique.CRITIQUE_DIR = self._cdir
        critique_review.CRITIQUE_REVIEWS_DIR = self._crdir
        proposals.PROPOSALS_DIR = self._pdir
        probe.PROBES_DIR = self._prdir

    def test_tick_holds_unreviewed_inbox_when_opencode_offline(self):
        harness.build_sample(appstate.RUNS_DIR / "run-1", app="Clock")
        c = critique.Critique(
            id="Clock-c1", repo="Clock", session_id="s1", status="done",
            note="inbox written", question=None, started="2026-12-04T00:00:00Z",
            bundle="run-1",
        )
        critique.save(c)
        inbox = critique.inbox_path(c)
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.write_text(json.dumps([{
            "title": "Fix timer", "argument": "why",
            "refs": [{"run_id": "run-1", "shot": "0001-home.png"}],
            "priority": "S2",
        }]), encoding="utf-8")

        with patch.object(server, "safe_client", lambda: None):
            server.tick()

        self.assertTrue(inbox.is_file(), "brief OpenCode outage must not bypass review")
        self.assertEqual(proposals.load("Clock"), [])

    def test_startup_critique_reviews_reconciles_orphaned_running_record(self):
        critique_review.CRITIQUE_REVIEWS_DIR.mkdir(parents=True, exist_ok=True)
        critique_review.save(critique_review.CritiqueReview(
            critique_id="Clock-orphan", repo="Clock", status="running",
            started="2026-12-04T00:00:00Z",
        ))
        n = server.startup_critique_reviews()
        self.assertEqual(n, 1)
        self.assertEqual(critique_review.review_gate("Clock-orphan"), "spawn")

    def test_last_hunt_sha_stamped_only_on_done_probe_not_failed_probe(self):
        fake = FakeOpenCode()
        url = fake.start()
        try:
            cli = Client(ServiceInfo(url=url, password="test-pw"))
            # 1) Probe fails bundle validation -> must NOT stamp last_hunt_sha
            p_bad = probe.start(
                "Clock", "emulator-5554", cli, None,
                appstate.RUNS_DIR / "probe-Clock-bad",
                self.app_dir, "com.crowleysimon.clock.debug", "badsha1",
            )
            fake.turn(p_bad.session_id, "succeeded")
            with patch.object(server, "safe_client", lambda: cli):
                server.tick()
            self.assertEqual(probe.load(p_bad.id).status, "failed")
            self.assertNotIn("Clock", autopilot.load_state()["last_hunt_sha"])

            # 2) Probe writes valid bundle -> stamps last_hunt_sha
            out_ok = appstate.RUNS_DIR / "probe-Clock-ok"
            p_ok = probe.start(
                "Clock", "emulator-5554", cli, None,
                out_ok, self.app_dir, "com.crowleysimon.clock.debug", "deadbee",
            )
            harness.build_sample(out_ok, app="Clock", source="probe")
            fake.turn(p_ok.session_id, "succeeded")
            with patch.object(server, "safe_client", lambda: cli):
                server.tick()
            self.assertEqual(probe.load(p_ok.id).status, "done")
            self.assertEqual(autopilot.load_state()["last_hunt_sha"].get("Clock"), "deadbee")
        finally:
            fake.stop()

    def test_server_context_landing_claim_propagates_to_orchestrator(self):
        server.DEFAULT_CONTEXT.landing.add("Clock")
        try:
            self.assertIn("Clock", server.DEFAULT_ORCHESTRATOR.busy_repos())
        finally:
            server.DEFAULT_CONTEXT.landing.discard("Clock")
        self.assertNotIn("Clock", server.DEFAULT_ORCHESTRATOR.busy_repos())

    def test_startup_worktrees_prunes_orphaned_and_keeps_active_worktrees(self):
        import subprocess
        import batch as batch_mod
        import runner
        import state as sweep_state

        orig_bdir = batch_mod.BATCH_DIR
        orig_qdir = sweep_state.QUEUE_DIR
        batch_mod.BATCH_DIR = self.tmp / "batches"
        sweep_state.QUEUE_DIR = self.tmp / "queues"
        notes_dir = self.tmp / "Notes"
        notes_dir.mkdir()
        for d in (self.app_dir, notes_dir):
            subprocess.run(["git", "-C", str(d), "init", "-q", "-b", "main"], check=True)
            subprocess.run(["git", "-C", str(d), "config", "user.email", "t@t"], check=True)
            subprocess.run(["git", "-C", str(d), "config", "user.name", "t"], check=True)
            (d / "A.kt").write_text("one\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(d), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(d), "commit", "-qm", "init"], check=True)
        registry.CONFIG_PATH.write_text(json.dumps({
            "apps": {
                "Clock": {"path": str(self.app_dir), "package": "com.crowleysimon.clock"},
                "Notes": {"path": str(notes_dir), "package": "com.crowleysimon.notes"},
            },
            "autopilot": {"enabled": False},
        }), encoding="utf-8")
        try:
            wt_clock = runner.ensure_worktree("Clock", self.app_dir)
            wt_notes = runner.ensure_worktree("Notes", notes_dir)
            # Active batch holds Clock; Notes is orphaned
            b = batch_mod.new_batch("Clock", ["t1"], "2026-12-22T00:00:00Z")
            batch_mod.save(b)
            removed = orchestrator.startup_worktrees()
            self.assertEqual(removed, 1)
            self.assertTrue(wt_clock.exists())
            self.assertFalse(wt_notes.exists())
            runner.cleanup_worktree("Clock", self.app_dir)
        finally:
            batch_mod.BATCH_DIR = orig_bdir
            sweep_state.QUEUE_DIR = orig_qdir

    def test_prove_queued_retains_key_while_job_executes_blocking_duplicate_enqueue(self):
        import queue
        import threading
        import appcontext

        class _StopLoop(BaseException):
            pass

        ctx = appcontext.AppContext(safe_client_fn=lambda: None)
        orch = orchestrator.Orchestrator(ctx)
        test_q: queue.Queue = ctx.prove_queue
        test_set: set = ctx.prove_queued
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        calls = []

        def slow_job(_c):
            started.set()
            release.wait(timeout=2)
            calls.append("first")
            finished.set()

        def dup_job(_c):
            calls.append("dup")

        def stop_job(_c):
            raise _StopLoop()

        def _run_loop():
            try:
                orch.prove_loop()
            except _StopLoop:
                pass

        key = ("batch-1", "task-1")
        t = threading.Thread(target=_run_loop, daemon=True)
        t.start()
        try:
            orch.enqueue(key, slow_job, needs_service=False)
            self.assertTrue(started.wait(timeout=2), "job never started")
            self.assertIn(key, test_set,
                          "prove_queued must retain key while job(c) runs")
            orch.enqueue(key, dup_job, needs_service=False)
            self.assertTrue(test_q.empty(),
                            "duplicate enqueue must be suppressed while job runs")
            release.set()
            self.assertTrue(finished.wait(timeout=2), "job never finished")
            deadline = 50
            while key in test_set and deadline > 0:
                threading.Event().wait(0.01)
                deadline -= 1
            self.assertNotIn(key, test_set,
                             "prove_queued must discard key after job finishes")
            self.assertEqual(calls, ["first"])

            # Verify needs_service=True with client=None also discards key
            orch.enqueue(("b2", "t2"), dup_job, needs_service=True)
            deadline = 50
            while ("b2", "t2") in test_set and deadline > 0:
                threading.Event().wait(0.01)
                deadline -= 1
            self.assertNotIn(("b2", "t2"), test_set)
            self.assertEqual(calls, ["first"])
        finally:
            test_q.put((("__stop__",), stop_job, False))
            t.join(timeout=2)

    def test_enqueue_autoland_updates_claim_sets_under_dispatch_lock(self):
        import landing
        import appcontext

        ctx = appcontext.AppContext()
        orch = orchestrator.Orchestrator(ctx)

        class _CheckedSet(set):
            def add(self, item):
                if not ctx.dispatch_lock.locked():
                    raise AssertionError(f"add({item!r}) without dispatch_lock")
                super().add(item)

            def discard(self, item):
                if not ctx.dispatch_lock.locked():
                    raise AssertionError(f"discard({item!r}) without dispatch_lock")
                super().discard(item)

        orig_land_dir = landing.LANDINGS_DIR
        landing.LANDINGS_DIR = self.tmp / "landings"
        ctx.autoland_waiting = _CheckedSet()
        ctx.landing = _CheckedSet()
        seen_states = []

        def fake_autoland(*args, **kwargs):
            seen_states.append((
                "Clock" in ctx.autoland_waiting,
                "Clock" in ctx.landing,
                ctx.dispatch_lock.locked(),
            ))
            return None

        try:
            with patch.object(landing, "ref_sha", return_value="abc1234"), \
                    patch.object(landing, "autoland", side_effect=fake_autoland):
                with ctx.dispatch_lock:
                    orch.enqueue_autoland(
                        "Clock", self.app_dir, "main", "foreman/work",
                        [{"sha": "abc1234", "subject": "fix", "when": ""}], "abc1234",
                    )
                _key, job, _needs = ctx.prove_queue.get_nowait()
                job(None)
            self.assertEqual(seen_states, [(False, True, False)])
            self.assertNotIn("Clock", ctx.autoland_waiting)
            self.assertNotIn("Clock", ctx.landing)
        finally:
            landing.LANDINGS_DIR = orig_land_dir

    def test_start_next_resume_critiques_and_autopilot_claim_slots_during_network_calls(self):
        import batch as batch_mod
        import dispatch
        import model_pool
        import appcontext
        from sweepbridge import Task, save_queue
        import state as sweep_state

        ctx = appcontext.AppContext()
        orch = orchestrator.Orchestrator(ctx)
        orig_bdir = batch_mod.BATCH_DIR
        orig_qdir = sweep_state.QUEUE_DIR
        batch_mod.BATCH_DIR = self.tmp / "batches"
        sweep_state.QUEUE_DIR = self.tmp / "queues"
        registry.CONFIG_PATH.write_text(json.dumps({
            "max_concurrent": 1,
            "model": "p/m",
            "apps": {
                "Clock": {"path": str(self.app_dir), "package": "com.crowleysimon.clock"},
            },
            "autopilot": {"enabled": True, "critique_enabled": True, "hunt_enabled": False},
        }), encoding="utf-8")
        reg = registry.load()
        try:
            # 1) resume_queued_critiques reserves slot & busy repo during restart_queued
            harness.build_sample(appstate.RUNS_DIR / "run-1", app="Clock")
            crit = critique.Critique(
                id="Clock-q1", repo="Clock", session_id="", status="queued",
                note="", question=None, started="2026-12-04T00:00:00Z",
                bundle="run-1",
            )
            critique.save(crit)
            observed = []

            def fake_restart(*args, **kwargs):
                observed.append((
                    orch.session_count(),
                    "Clock" in orch.busy_repos(),
                    ctx.dispatch_lock.locked(),
                ))
                raise OSError("network flake")

            with patch.object(model_pool, "resolve_for_role",
                              return_value=({"providerID": "p", "id": "m"}, "paid")), \
                    patch.object(critique, "restart_queued", side_effect=fake_restart):
                orch.resume_queued_critiques(object(), reg, "full")
            self.assertEqual(observed, [(1, True, False)])
            self.assertEqual(orch.session_count(), 0)
            self.assertNotIn("Clock", orch.busy_repos())
            critique.save(critique.Critique(
                id="Clock-q1", repo="Clock", session_id="", status="done",
                note="", question=None, started="2026-12-04T00:00:00Z",
                bundle="run-1",
            ))

            # 2) start_next reserves slot & busy repo during dispatch.start_entry
            save_queue("Clock", [Task(
                id="t1", repo="Clock", rule_id="r", severity="S2",
                finding_id="f1", summary="s", evidence=(), attempts=0, status="pending",
            )])
            b = batch_mod.new_batch("Clock", ["t1"], "2026-12-04T00:00:00Z")
            batch_mod.save(b)
            observed.clear()

            def fake_start_entry(*args, **kwargs):
                observed.append((
                    orch.session_count(),
                    "Clock" in orch.busy_repos(),
                    ctx.dispatch_lock.locked(),
                ))
                raise ValueError("boom")

            with patch.object(model_pool, "select_dispatch_model",
                              return_value=({"providerID": "p", "id": "m"}, "paid")), \
                    patch.object(dispatch, "start_entry", side_effect=fake_start_entry):
                self.assertFalse(orch.start_next(b.id, object()))
            self.assertEqual(observed, [(1, True, False)])
            self.assertEqual(orch.session_count(), 0)
            self.assertNotIn("Clock", ctx.dispatch_starting)
            self.assertNotIn("Clock", orch.busy_repos())

            # 3) autopilot_tick reserves slot & busy repo during critique.start
            from bundle import read_bundle
            bnd = read_bundle(appstate.RUNS_DIR / "run-1")
            observed.clear()

            def fake_crit_start(*args, **kwargs):
                observed.append((
                    orch.session_count(),
                    "Clock" in orch.busy_repos(),
                    ctx.dispatch_lock.locked(),
                ))
                raise OSError("network down")

            with patch.object(orch, "current_ap_mode",
                              return_value=("full", "ok", autopilot.load_config(), None)), \
                    patch.object(autopilot, "prune_due", return_value=False), \
                    patch.object(autopilot, "pick_critique_candidate",
                                 return_value=("Clock", "run-1", bnd)), \
                    patch.object(model_pool, "resolve_for_role",
                                 return_value=({"providerID": "p", "id": "m"}, "paid")), \
                    patch.object(critique, "start", side_effect=fake_crit_start):
                orch.autopilot_tick(object())
            self.assertEqual(observed, [(1, True, False)])
            self.assertEqual(orch.session_count(), 0)
            self.assertNotIn("Clock", orch.busy_repos())
        finally:
            batch_mod.BATCH_DIR = orig_bdir
            sweep_state.QUEUE_DIR = orig_qdir

    def test_auto_land_tick_catches_refusal_from_repair_start(self):
        import contextlib
        import io
        import landing
        import repair
        import appcontext
        from runner import Refusal

        ctx = appcontext.AppContext()
        orch = orchestrator.Orchestrator(ctx)
        orig_ldir = landing.LANDINGS_DIR
        orig_rdir = repair.REPAIR_DIR
        landing.LANDINGS_DIR = self.tmp / "landings"
        repair.REPAIR_DIR = self.tmp / "repairs"
        registry.CONFIG_PATH.write_text(json.dumps({
            "max_concurrent": 1,
            "model": "p/m",
            "apps": {
                "Clock": {
                    "path": str(self.app_dir),
                    "package": "com.crowleysimon.clock",
                    "auto_land": True,
                },
            },
            "autopilot": {"enabled": False},
        }), encoding="utf-8")
        try:
            rec = landing.Landing(
                id="Clock-20261222T000000000000Z",
                repo="Clock",
                base="main",
                from_branch="foreman/work",
                pre="aaa1111",
                post="",
                commits=({"sha": "bbb2222", "subject": "fix: x", "when": ""},),
                status="failed",
                note="gate: exit 1",
                gate={"runs": []},
                started="2026-12-22T00:00:00Z",
                finished="2026-12-22T00:01:00Z",
                mode="auto",
                tier="gate",
                lineage_id="lin-1",
                work_tip="bbb2222",
            )
            landing.save(rec)
            buf = io.StringIO()
            with patch.object(landing, "preconditions",
                              return_value=("main", "foreman/work", list(rec.commits))), \
                    patch.object(landing, "active_pending_commits",
                                 return_value=list(rec.commits)), \
                    patch.object(landing, "ref_sha", return_value="bbb2222"), \
                    patch.object(repair, "start",
                                 side_effect=Refusal("Clock: worktree locked")), \
                    contextlib.redirect_stdout(buf):
                done = orch.auto_land_tick(object())
            self.assertEqual(done, 0)
            self.assertNotIn("Clock", ctx.repair_starting)
            self.assertIn("Clock", buf.getvalue())
            self.assertIn("worktree locked", buf.getvalue())
        finally:
            landing.LANDINGS_DIR = orig_ldir
            repair.REPAIR_DIR = orig_rdir

    def test_prove_loop_runs_distinct_repos_concurrently_and_serializes_same_repo(self):
        import threading
        import appcontext

        class _StopLoop(BaseException):
            pass

        ctx = appcontext.AppContext()
        orch = orchestrator.Orchestrator(ctx)
        test_q = ctx.prove_queue
        test_set = ctx.prove_queued

        registry.CONFIG_PATH.write_text(json.dumps({
            "max_concurrent": 2,
            "apps": {
                "Clock": {"path": str(self.app_dir), "package": "com.crowleysimon.clock"},
            },
            "autopilot": {"enabled": False},
        }), encoding="utf-8")

        clock1_started = threading.Event()
        notes_started = threading.Event()
        clock1_can_finish = threading.Event()
        all_done = threading.Event()
        state_lock = threading.Lock()
        repo_active = {"Clock": 0, "Notes": 0}
        repo_max = {"Clock": 0, "Notes": 0}
        order = []
        done_count = {"n": 0}

        def _enter(repo: str, tag: str) -> None:
            with state_lock:
                repo_active[repo] += 1
                repo_max[repo] = max(repo_max[repo], repo_active[repo])
                order.append(f"start:{tag}")

        def _exit(repo: str, tag: str) -> None:
            with state_lock:
                repo_active[repo] -= 1
                order.append(f"end:{tag}")
                done_count["n"] += 1
                if done_count["n"] == 3:
                    all_done.set()

        def job_clock1(_c):
            _enter("Clock", "clock1")
            clock1_started.set()
            notes_started.wait(timeout=2)
            clock1_can_finish.wait(timeout=2)
            _exit("Clock", "clock1")

        def job_clock2(_c):
            _enter("Clock", "clock2")
            _exit("Clock", "clock2")

        def job_notes1(_c):
            _enter("Notes", "notes1")
            notes_started.set()
            clock1_started.wait(timeout=2)
            clock1_can_finish.set()
            _exit("Notes", "notes1")

        def stop_job(_c):
            raise _StopLoop()

        def _run_loop():
            try:
                orch.prove_loop()
            except _StopLoop:
                pass

        t = threading.Thread(target=_run_loop, daemon=True)
        t.start()
        try:
            orch.enqueue(("prove", "Clock", "t1"), job_clock1, needs_service=False)
            orch.enqueue(("prove", "Clock", "t2"), job_clock2, needs_service=False)
            orch.enqueue(("prove", "Notes", "t1"), job_notes1, needs_service=False)

            self.assertTrue(clock1_started.wait(timeout=2), "clock1 never started")
            self.assertTrue(notes_started.wait(timeout=2), "notes1 did not run concurrently with clock1")
            self.assertTrue(all_done.wait(timeout=2), f"jobs did not complete: {order}")
            self.assertEqual(repo_max["Clock"], 1, f"same-repo jobs overlapped: {order}")
            self.assertLess(order.index("end:clock1"), order.index("start:clock2"), order)
            self.assertEqual(test_set, set())
        finally:
            test_q.put((("__stop__",), stop_job, False))
            t.join(timeout=2)

    def test_autopilot_hunt_skips_when_emulator_busy_due_to_active_probe(self):
        import emu_gate
        import appcontext

        ctx = appcontext.AppContext()
        orch = orchestrator.Orchestrator(ctx)
        registry.CONFIG_PATH.write_text(json.dumps({
            "max_concurrent": 2,
            "model": "p/m",
            "apps": {
                "Clock": {"path": str(self.app_dir), "package": "com.crowleysimon.clock"},
                "Notes": {"path": str(self.app_dir), "package": "com.crowleysimon.notes"},
            },
            "autopilot": {"enabled": True, "critique_enabled": False, "hunt_enabled": True},
        }), encoding="utf-8")
        with patch.object(orch, "current_ap_mode",
                          return_value=("full", "ok", autopilot.load_config(), None)), \
                patch.object(autopilot, "prune_due", return_value=False), \
                patch.object(autopilot, "budget_due", return_value=False), \
                patch.object(autopilot, "pick_critique_candidate", return_value=None), \
                patch.object(autopilot, "pick_hunt_candidate", return_value="Notes") as mock_pick, \
                patch.object(emu_gate, "emulator_busy", return_value="active probe Clock-1", create=True):
            done = orch.autopilot_tick(object())
        self.assertEqual(done, 0)
        mock_pick.assert_not_called()

    def test_startup_reconcile_all_reconciles_budgets_and_factory_runs(self):
        import budget
        import factory

        orig_bruns = budget.RUNS_DIR
        orig_fdir = factory.FACTORY_DIR
        budget.RUNS_DIR = self.tmp / "budget_runs"
        factory.FACTORY_DIR = self.tmp / "factory_runs"
        budget.RUNS_DIR.mkdir(parents=True, exist_ok=True)
        factory.FACTORY_DIR.mkdir(parents=True, exist_ok=True)
        try:
            appstate.write_json(budget.RUNS_DIR / "budget-orphan.json", {
                "id": "budget-orphan",
                "status": "running",
                "started": "2026-12-22T00:00:00Z",
                "finished": "",
            })
            factory.save_job(factory.FactoryJob(
                id="Clock-orphan", repo="Clock", prompt="Add widget",
                status="running", started="2026-12-22T00:00:00Z",
            ))
            counts = orchestrator.startup_reconcile_all(None)
            self.assertEqual(counts["budgets"], 1)
            self.assertEqual(counts["factory_runs"], 1)
            brec = json.loads((budget.RUNS_DIR / "budget-orphan.json").read_text(encoding="utf-8"))
            self.assertEqual(brec["status"], "failed")
            self.assertEqual(brec["error"], "interrupted by server restart")
            fjob = factory.load_job("Clock-orphan")
            self.assertEqual(fjob.status, "failed")
            self.assertEqual(fjob.error, "interrupted by server restart")
        finally:
            budget.RUNS_DIR = orig_bruns
            factory.FACTORY_DIR = orig_fdir


class LatestBundleSelectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._runs = appstate.RUNS_DIR
        appstate.RUNS_DIR = self.tmp / "runs"
        appstate.RUNS_DIR.mkdir()

    def tearDown(self):
        appstate.RUNS_DIR = self._runs

    def _write(self, rid, app, started, **over):
        return harness.write_bundle_at(
            appstate.RUNS_DIR / rid, app=app, started=started, **over
        )

    def test_orders_by_started_then_id_and_skips_corrupt_newer_bundles(self):
        self._write("run-older", "Clock", "2026-01-01T00:00:00Z")
        self._write("run-a", "Clock", "2026-02-01T00:00:00Z")
        self._write("run-b", "Clock", "2026-02-01T00:00:00Z")
        self._write("run-other", "Notes", "2026-05-01T00:00:00Z")
        corrupt = self._write("run-zzz", "Clock", "2026-06-01T00:00:00Z")
        (corrupt / "shots" / "0001-home.png").unlink()
        rid, bnd = server._latest_bundle("Clock")
        self.assertEqual(rid, "run-b")
        self.assertEqual(bnd.meta.app, "Clock")

    def test_fully_reads_only_matching_meta_candidates(self):
        self._write("run-clock", "Clock", "2026-02-01T00:00:00Z")
        self._write("run-notes", "Notes", "2026-03-01T00:00:00Z")
        corrupt = self._write("run-clock-bad", "Clock", "2026-04-01T00:00:00Z")
        (corrupt / "logcat.txt").unlink()
        orig = server.read_bundle
        seen = []

        def spy(path):
            seen.append(Path(path).name)
            return orig(path)

        with patch.object(server, "read_bundle", new=spy):
            rid, _ = server._latest_bundle("Clock")
        self.assertEqual(rid, "run-clock")
        self.assertEqual(seen, ["run-clock-bad", "run-clock"])


class HttpServerErrorHandlingTest(unittest.TestCase):
    def test_foreman_http_server_silences_client_disconnect_errors(self):
        import contextlib
        import io
        httpd = server.ForemanHTTPServer(("127.0.0.1", 0),
                                         server.ForemanRequestHandler)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                for exc in (BrokenPipeError(), ConnectionResetError()):
                    try:
                        raise exc
                    except OSError:
                        httpd.handle_error(None, ("127.0.0.1", 1))
            self.assertEqual(buf.getvalue(), "")
        finally:
            httpd.server_close()


class BundlesCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._runs = appstate.RUNS_DIR
        appstate.RUNS_DIR = self.tmp / "runs"
        appstate.RUNS_DIR.mkdir()

    def tearDown(self):
        appstate.RUNS_DIR = self._runs

    def _write(self, rid, app, started="2026-01-01T00:00:00Z", **over):
        return harness.write_bundle_at(
            appstate.RUNS_DIR / rid, app=app, started=started, **over
        )

    def test_bundles_cache_avoids_reparsing_unchanged_runs(self):
        self._write("run-a", "Clock")
        self._write("run-b", "Notes")
        orig = server.read_bundle
        seen = []

        def spy(root):
            seen.append(Path(root).name)
            return orig(root)

        with patch.object(server, "read_bundle", new=spy):
            first = server._bundles()
            self.assertEqual([rid for rid, _ in first], ["run-a", "run-b"])
            self.assertEqual(seen, ["run-a", "run-b"])
            seen.clear()
            second = server._bundles()
            self.assertEqual([rid for rid, _ in second], ["run-a", "run-b"])
            self.assertEqual(seen, [], "unchanged runs must come from cache")

    def test_bundles_cache_invalidates_on_modified_added_and_corrupt_runs(self):
        self._write("run-a", "Clock")
        self.assertEqual(server._bundles()[0][1].meta.app, "Clock")

        self._write("run-a", "Weather")
        got = server._bundles()
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0][1].meta.app, "Weather")

        second = self._write("run-b", "Notes")
        self.assertEqual([rid for rid, _ in server._bundles()],
                         ["run-a", "run-b"])

        (second / "logcat.txt").unlink()
        self.assertEqual([rid for rid, _ in server._bundles()], ["run-a"])

    def test_bundles_cache_respects_a_replaced_reader(self):
        self._write("run-a", "Clock")
        server._bundles()
        sentinel = object()
        with patch.object(server, "read_bundle", new=lambda root: sentinel):
            got = server._bundles()
        self.assertEqual(got, [("run-a", sentinel)])


class AppContextDecouplingTest(unittest.TestCase):
    def setUp(self):
        import shutil
        import batch as batch_mod

        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self._runs = appstate.RUNS_DIR
        self._bdir = batch_mod.BATCH_DIR
        self._cdir = critique.CRITIQUE_DIR
        self._prdir = probe.PROBES_DIR
        appstate.RUNS_DIR = self.tmp / "runs"
        batch_mod.BATCH_DIR = self.tmp / "batches"
        critique.CRITIQUE_DIR = self.tmp / "critiques"
        probe.PROBES_DIR = self.tmp / "probes"
        appstate.RUNS_DIR.mkdir(parents=True)
        batch_mod.BATCH_DIR.mkdir(parents=True)
        critique.CRITIQUE_DIR.mkdir(parents=True)
        probe.PROBES_DIR.mkdir(parents=True)

    def tearDown(self):
        import batch as batch_mod

        appstate.RUNS_DIR = self._runs
        batch_mod.BATCH_DIR = self._bdir
        critique.CRITIQUE_DIR = self._cdir
        probe.PROBES_DIR = self._prdir

    def test_orchestrator_and_server_are_decoupled_without_bind_host_or_private_reexports(self):
        import appcontext

        self.assertFalse(hasattr(orchestrator, "bind_host"))
        self.assertFalse(hasattr(orchestrator, "_HOST"))
        self.assertFalse(hasattr(orchestrator, "_h"))
        for name in (
            "_DISPATCH_LOCK", "_LANDING", "_PROVE_QUEUE", "_PROVE_QUEUED",
            "_HAND_PROVE_WAITING", "_AUTOLAND_WAITING", "_REPAIR_STARTING",
            "_HUNT_STARTING", "_INSTALL_JOB", "_busy_repos", "_session_count",
            "_auto_dispatch", "_auto_land_tick", "_autopilot_tick",
        ):
            self.assertFalse(hasattr(server, name), f"server.{name} must be removed")

        ctx1 = appcontext.AppContext()
        ctx2 = appcontext.AppContext()
        orch1 = orchestrator.Orchestrator(ctx1)
        orch2 = orchestrator.Orchestrator(ctx2)
        ctx1.landing.add("Clock")
        self.assertIn("Clock", orch1.busy_repos())
        self.assertNotIn("Clock", orch2.busy_repos())

    def test_batch_index_caches_and_preserves_lookup_semantics(self):
        import appcontext
        import batch as batch_mod

        b1 = batch_mod.Batch(
            id="Clock-1",
            repo="Clock",
            started="2026-12-01T00:00:00Z",
            gate={"passed": True, "reason": "ok-1"},
            entries=(
                batch_mod.Entry(
                    task_id="t1", repo="Clock", status="failed", note="boom",
                    proof={"commit": "abc1234567"},
                ),
                batch_mod.Entry(
                    task_id="t2", repo="Clock", status="done", note="fixed",
                    proof={"commit": "abc1"},
                ),
            ),
        )
        b2 = batch_mod.Batch(
            id="Clock-2",
            repo="Clock",
            started="2026-12-02T00:00:00Z",
            gate={"passed": False, "reason": "fail-2"},
            entries=(
                batch_mod.Entry(
                    task_id="t1", repo="Clock", status="done", note="recovered",
                    proof=None,
                ),
                batch_mod.Entry(
                    task_id="t3", repo="Clock", status="failed", note="still bad",
                    proof={"commit": "def9999"},
                ),
            ),
        )
        batch_mod.save(b1)
        batch_mod.save(b2)
        idx = appcontext.BatchIndex()
        orig_load = batch_mod.load
        calls = []

        def spy(bid):
            calls.append(bid)
            return orig_load(bid)

        with patch.object(batch_mod, "load", side_effect=spy):
            self.assertEqual(idx.last_gate_for("Clock"), {"passed": False, "reason": "fail-2"})
            self.assertEqual(len(calls), 2)
            calls.clear()
            self.assertEqual(idx.task_last_error("Clock", "t1"), "")
            self.assertEqual(idx.task_last_error("Clock", "t3"), "still bad")
            self.assertEqual(idx.task_for_sha("Clock", "abc1"), "t2")
            self.assertEqual(idx.task_for_sha("Clock", "abc123"), "t1")
            self.assertEqual(idx.status_counts(), {"failed": 2, "done": 2})
            self.assertEqual(len(idx.summary_matches_for("Clock")), 3)
            self.assertEqual(calls, [], "unchanged batch directory must stay cached")

            b3 = batch_mod.Batch(
                id="Clock-3",
                repo="Clock",
                started="2026-12-03T00:00:00Z",
                gate={"passed": True, "reason": "ok-3"},
                entries=(
                    batch_mod.Entry(
                        task_id="t3", repo="Clock", status="done", note="", proof=None,
                    ),
                ),
            )
            batch_mod.save(b3)
            self.assertEqual(idx.last_gate_for("Clock"), {"passed": True, "reason": "ok-3"})
            self.assertEqual(idx.task_last_error("Clock", "t3"), "")
            self.assertEqual(len(calls), 3)

    def test_previous_bundle_uses_metadata_only_scan(self):
        harness.write_bundle_at(appstate.RUNS_DIR / "run-1", app="Clock",
                                started="2026-09-30T10:00:00Z")
        harness.write_bundle_at(appstate.RUNS_DIR / "run-2", app="Clock",
                                started="2026-09-30T10:05:00Z")
        harness.write_bundle_at(appstate.RUNS_DIR / "run-other", app="Notes",
                                started="2026-09-30T10:08:00Z")
        corrupt = harness.write_bundle_at(appstate.RUNS_DIR / "run-3", app="Clock",
                                          started="2026-09-30T10:10:00Z")
        (corrupt / "logcat.txt").unlink()
        harness.write_bundle_at(appstate.RUNS_DIR / "run-11", app="Clock",
                                started="2026-09-30T10:55:00Z")

        orig_read = server.read_bundle
        seen_full = []

        def spy_full(path):
            seen_full.append(Path(path).name)
            return orig_read(path)

        with patch.object(server, "read_bundle", new=spy_full):
            prev = server._previous_bundle("run-11")
        self.assertIsNotNone(prev)
        self.assertEqual(prev.root.name, "run-2")
        self.assertEqual(seen_full, ["run-3", "run-2"])

    def test_concurrent_caches_and_warning_dedup_are_thread_safe(self):
        import io
        import contextlib
        import threading
        import appcontext
        import batch as batch_mod

        harness.write_bundle_at(appstate.RUNS_DIR / "run-a", app="Clock")
        batch_mod.save(batch_mod.new_batch("Clock", ["t1"], "2026-12-22T00:00:00Z"))
        (critique.CRITIQUE_DIR / "bad-1.json").write_text("{corrupt", encoding="utf-8")

        ctx = appcontext.AppContext()
        errors: list[BaseException] = []
        stderr_buf = io.StringIO()

        def worker(i: int) -> None:
            try:
                for j in range(10):
                    ctx.bundle_index.all_bundles(appstate.RUNS_DIR)
                    ctx.batch_index.snapshot()
                    ctx.critiques_or_warn()
                    ctx.cached_pending_count(lambda: i + j, ttl=0.0)
                    if j % 3 == 0:
                        ctx.invalidate_pending_cache()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        with contextlib.redirect_stderr(stderr_buf):
            threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
        self.assertEqual(errors, [])
        self.assertEqual(stderr_buf.getvalue().count("skipping unreadable critique bad-1"), 1)

        # In-flight pending computation must not clobber a concurrent invalidation.
        entered = threading.Event()
        release = threading.Event()

        def slow_count() -> int:
            entered.set()
            release.wait(timeout=2)
            return 99

        t = threading.Thread(target=lambda: ctx.cached_pending_count(slow_count, ttl=60.0))
        t.start()
        self.assertTrue(entered.wait(timeout=2))
        ctx.invalidate_pending_cache()
        release.set()
        t.join(timeout=2)
        self.assertEqual(ctx.pending_cache["at"], 0.0)

    def test_ascii_port_and_content_length_validation_and_timeouts(self):
        import io
        import subprocess

        self.assertIsNone(server._parse_host_port("localhost:٨٠"))
        self.assertIsNone(server._parse_host_port("[::1]:²"))
        self.assertEqual(server._parse_host_port("localhost:80"), ("localhost", 80))

        for bad_len in ("-1", "+5", "1_0", "²", "٨٠"):
            h = object.__new__(server.ForemanRequestHandler)
            h.headers = {"Content-Length": bad_len}
            h.rfile = io.BytesIO(b"{}")
            payload, refusal = h._json_body()
            self.assertIsNone(payload)
            self.assertEqual(refusal[0], 400, f"should reject Content-Length={bad_len!r}")

        recorded = {}

        def fake_run(cmd, **kwargs):
            recorded["cmd"] = cmd
            recorded["kwargs"] = kwargs
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch.object(server, "client", side_effect=OSError("down")), \
                patch.object(server.subprocess, "run", side_effect=fake_run):
            self.assertFalse(server.ensure_service())
        self.assertEqual(recorded["kwargs"].get("timeout"), 30)

        import routes_autopilot
        import routes_landings
        import routes_proposals
        import routes_runs

        for mod in (routes_autopilot, routes_proposals, routes_landings, routes_runs):
            for table in ("GET_EXACT", "GET_PATTERNS", "POST_EXACT", "POST_PATTERNS"):
                self.assertTrue(hasattr(mod, table), f"{mod.__name__}.{table} missing")

    def test_batch_diff_timeout_and_land_bg_locked_discard(self):
        import re
        import subprocess
        import appcontext
        import batch as batch_mod
        import landing
        import routes_runs

        b = batch_mod.new_batch("Clock", ["t1"], "2026-12-22T00:00:00Z")
        batch_mod.save(b)
        repo_dir = self.tmp / "Clock"
        repo_dir.mkdir()
        sent = {}

        class _FakeReq:
            path = f"/api/batches/{b.id}/diff?commits=abcdef1"

            def _send(self, status, body, ctype):
                sent["status"] = status
                sent["body"] = body
                return True

        ctx = appcontext.AppContext(app_root_fn=lambda _r: repo_dir)
        match = re.match(r"^/api/batches/([A-Za-z0-9._-]+)/diff$", f"/api/batches/{b.id}/diff")
        seen_timeout = {}

        def fake_git_timeout(cmd, **kwargs):
            seen_timeout["val"] = kwargs.get("timeout")
            raise subprocess.TimeoutExpired(cmd, 120)

        with patch.object(routes_runs.subprocess, "run", side_effect=fake_git_timeout):
            routes_runs._get_batch_diff(_FakeReq(), ctx, match)
        self.assertEqual(seen_timeout["val"], 120)
        self.assertEqual(sent["status"], 504)

        class _CheckedSet(set):
            def discard(self, item):
                if not ctx.dispatch_lock.locked():
                    raise AssertionError(f"discard({item!r}) without dispatch_lock")
                super().discard(item)

        orig_ldir = landing.LANDINGS_DIR
        landing.LANDINGS_DIR = self.tmp / "landings"
        try:
            rec = landing.new_record("Clock", "main", "foreman/work", "aaa1111", [])
            ctx.landing = _CheckedSet({"Clock"})
            orch = orchestrator.Orchestrator(ctx)
            with patch.object(landing, "land", side_effect=RuntimeError("boom")):
                server._land_bg(rec, ctx=ctx, orch=orch)
            self.assertNotIn("Clock", ctx.landing)
        finally:
            landing.LANDINGS_DIR = orig_ldir


if __name__ == "__main__":
    unittest.main()
