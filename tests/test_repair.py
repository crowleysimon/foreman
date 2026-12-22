import dataclasses
import subprocess
import tempfile
import unittest
from pathlib import Path

import appstate
import repair
import runner
from fake_opencode import FakeOpenCode
from landing import Landing
from opencode_client import Client, ServiceInfo

MODEL = {"providerID": "deepseek", "id": "deepseek-flash"}

GATE_RUN_STDOUT = (
    "...[truncated]...\n"
    "> Task :app:testDebugUnitTest\n\n"
    "BrowseFlowTest > theSavedBookmarkIsVisibleOnTheBookmarksScreen FAILED\n"
    "    java.lang.AssertionError at BrowseFlowTest.kt:346\n\n"
    "> Task :app:testDebugUnitTest FAILED\n"
)

GATE = {
    "passed": False,
    "reason": ":app:testDebugUnitTest failed (exit 1)",
    "runs": [{
        "command": "./gradlew :app:testDebugUnitTest",
        "exit_code": 1,
        "test_count": 420,
        "failures": 1,
        "stdout": GATE_RUN_STDOUT,
    }],
}


def a_failed_landing(repo="Clock", lid="Clock-20261017T000000000000Z",
                     note="gate: :app:testDebugUnitTest failed (exit 1)",
                     status="failed", gate=GATE):
    return Landing(id=lid, repo=repo, base="main", from_branch="foreman/work",
                   pre="deadbeef", post="",
                   commits=({"sha": "aaa111", "subject": "fix(Clock): t1",
                             "when": "2026-10-17T00:00:00+10:00"},),
                   status=status, note=note, gate=gate,
                   started="2026-10-17T00:00:00Z",
                   finished="2026-10-17T00:01:00Z")


class RepairTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._real = repair.REPAIR_DIR
        repair.REPAIR_DIR = self.dir / "repairs"
        self.repo_path = self.dir / "Clock"
        self.repo_path.mkdir()
        subprocess.run(["git", "-C", str(self.repo_path), "init", "-q", "-b", "main"], check=True)
        subprocess.run(["git", "-C", str(self.repo_path), "config", "user.email", "t@t"], check=True)
        subprocess.run(["git", "-C", str(self.repo_path), "config", "user.name", "t"], check=True)
        (self.repo_path / "X.kt").write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo_path), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.repo_path), "commit", "-qm", "init"], check=True)
        self.fake = FakeOpenCode()
        url = self.fake.start()
        self.client = Client(ServiceInfo(url=url, password="test-pw"))
        self.record = a_failed_landing()

    def tearDown(self):
        runner.cleanup_worktree("Clock", self.repo_path)
        self.fake.stop()
        repair.REPAIR_DIR = self._real

    def start(self, record=None):
        return repair.start("Clock", self.repo_path, record or self.record,
                            self.client, MODEL, repair.REPAIR_PERMISSIONS)

    def test_start_creates_a_session_and_prompts_the_brief(self):
        r = self.start()
        wt = runner.worktree_path("Clock")
        self.assertEqual(r.status, "running")
        self.assertEqual(r.landing, self.record.id)
        brief = self.fake.prompts(r.session_id)[0]
        self.assertIn("Clock", brief)
        self.assertIn(str(wt), brief)
        self.assertIn("foreman/work", brief)
        self.assertIn("main", brief)
        self.assertIn("gate: :app:testDebugUnitTest failed (exit 1)", brief)
        self.assertIn(
            "BrowseFlowTest > theSavedBookmarkIsVisibleOnTheBookmarksScreen "
            "FAILED", brief)
        self.assertIn("question", brief)
        self.assertIn("Commit the fix", brief)
        cur = subprocess.run(
            ["git", "-C", str(self.repo_path), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertEqual(cur, "main")

    def test_start_roots_the_session_in_the_app_repo_with_the_model(self):
        r = self.start()
        wt = runner.worktree_path("Clock")
        session = self.fake.state.sessions[r.session_id]
        self.assertEqual(session["directory"], str(wt))
        self.assertEqual(session["model"], MODEL)
        self.assertEqual(session["create_permissions"],
                         appstate.coding_permissions(wt))
        self.assertNotIn(appstate.development_permission(),
                         session["create_permissions"])

    def test_start_tier3_emulator_adds_bundle_dir_to_permissions(self):
        orig_runs = appstate.RUNS_DIR
        appstate.RUNS_DIR = self.dir / "runs"
        try:
            bdir = appstate.RUNS_DIR / "autoland-Clock-1"
            bdir.mkdir(parents=True)
            rec = Landing(
                id="Clock-20261222T000000000000Z",
                repo="Clock",
                base="main",
                from_branch="foreman/work",
                pre="deadbeef",
                post="",
                commits=({"sha": "aaa111", "subject": "fix: keypad", "when": "2026-12-22T00:00:00Z"},),
                status="failed",
                note="emulator: contract check failed",
                gate=None,
                started="2026-12-22T00:00:00Z",
                finished="2026-12-22T00:01:00Z",
                tier="emulator",
                bundle="autoland-Clock-1",
                findings=({"rule_id": "no-crash-or-anr", "shot": "0001-home.png", "measured": "crash", "expected": "none"},),
            )
            r = self.start(rec)
            wt = runner.worktree_path("Clock")
            perms = self.fake.state.sessions[r.session_id]["create_permissions"]
            self.assertEqual(perms, appstate.coding_permissions(wt, extra_dirs=(bdir,)))
            ext = {rule["resource"] for rule in perms if rule.get("action") == "external_directory"}
            self.assertIn(str(bdir / "*"), ext)
        finally:
            appstate.RUNS_DIR = orig_runs

    def test_a_conflict_brief_names_the_merge_to_make(self):
        rec = a_failed_landing(note="merge conflict; resolve by hand",
                               gate=None)
        r = self.start(rec)
        brief = self.fake.prompts(r.session_id)[0]
        self.assertIn("conflict", brief.lower())
        self.assertIn("merge", brief.lower())
        self.assertIn("main", brief)
        self.assertIn("foreman/work", brief)

    def test_the_brief_survives_a_gate_without_recorded_runs(self):
        rec = a_failed_landing(note="gate: something failed", gate=None)
        r = self.start(rec)
        brief = self.fake.prompts(r.session_id)[0]
        self.assertIn("gate: something failed", brief)

    def test_poll_parks_on_a_question(self):
        r = self.start()
        self.fake.ask(r.session_id, "Which behaviour is right?")
        r2 = repair.poll(r, self.client)
        self.assertEqual(r2.status, "parked")
        self.assertEqual(r2.question["title"], "Which behaviour is right?")
        self.assertEqual(repair.load(r.id).status, "parked")

    def test_poll_done_when_the_session_finishes(self):
        r = self.start()
        self.fake.turn(r.session_id)
        r2 = repair.poll(r, self.client)
        self.assertEqual(r2.status, "done")
        self.assertEqual(repair.load(r.id).status, "done")

    def test_poll_failed_when_the_session_failed(self):
        r = self.start()
        self.fake.turn(r.session_id, outcome="failed")
        r2 = repair.poll(r, self.client)
        self.assertEqual(r2.status, "failed")
        self.assertIn("failed", r2.note)

    def test_an_outage_pauses_rather_than_fails(self):
        r = self.start()
        dead = Client(ServiceInfo(url="http://127.0.0.1:1", password="x"),
                      timeout=1.0)
        r2 = repair.poll(r, dead)
        self.assertEqual(r2.status, "running", "an outage is not a verdict")

    def test_a_service_error_fails_the_repair(self):
        r = self.start()
        ghost = dataclasses.replace(r, session_id="ses_ghost")
        r2 = repair.poll(ghost, self.client)
        self.assertEqual(r2.status, "failed")
        self.assertIn("poll failed", r2.note)

    def test_repairable_names_the_agent_fixable_failures(self):
        self.assertTrue(repair.repairable(self.record))
        self.assertTrue(repair.repairable(
            a_failed_landing(note="merge conflict; resolve by hand",
                             gate=None)))
        self.assertFalse(repair.repairable(a_failed_landing(
            note="interrupted: the server restarted while this ran",
            gate=None)))
        self.assertFalse(repair.repairable(a_failed_landing(
            note="could not start the landing: boom", gate=None)))
        self.assertFalse(repair.repairable(
            a_failed_landing(note="", status="passed", gate=None)))

    def test_active_and_latest_lookups(self):
        r = self.start()
        self.assertIsNotNone(repair.active_for("Clock"))
        self.assertEqual(repair.latest_for("Clock").id, r.id)
        self.assertIsNone(repair.active_for("Browser"))
        self.assertIsNone(repair.latest_for("Browser"))
        done = repair.replace_and_save(r, status="done", question=None)
        self.assertIsNone(repair.active_for("Clock"))
        self.assertEqual(repair.latest_for("Clock").id, done.id)
        self.assertEqual(repair.latest_by_repo()["Clock"].id, done.id)

    def test_load_all_skips_a_corrupt_record_and_load_still_raises(self):
        r = self.start()
        bad = repair.REPAIR_DIR / "bad.json"
        bad.write_text("{not json")
        (repair.REPAIR_DIR / "dir.json").mkdir()      # a directory, not a record
        good, bad_ids = repair.load_all()
        self.assertEqual([x.id for x in good], [r.id])
        self.assertEqual(bad_ids, ["bad", "dir"])
        with self.assertRaises(ValueError) as ctx:
            repair.load("bad")
        self.assertIn("bad.json", str(ctx.exception))

    def test_a_wrong_shaped_record_names_the_file(self):
        repair.REPAIR_DIR.mkdir(parents=True, exist_ok=True)
        (repair.REPAIR_DIR / "shape.json").write_text('{"id": "x"}')
        with self.assertRaises(ValueError) as ctx:
            repair.load("shape")
        self.assertIn("shape.json", str(ctx.exception))

    def test_tmp_leftovers_are_not_repairs(self):
        r = self.start()
        (repair.REPAIR_DIR / ".tmp-x.json").write_text("{}")
        self.assertEqual(repair.list_repairs(), [r.id])

    def test_repairable_and_brief_cover_emulator_and_review_failures(self):
        emu_rec = Landing(
            id="Clock-emu", repo="Clock", base="main", from_branch="foreman/work",
            pre="deadbeef", post="",
            commits=({"sha": "aaa111", "subject": "fix(Clock): t1", "when": "2026-11-26T00:00:00Z"},),
            status="failed", note="contract check failed", gate=None,
            started="2026-11-26T00:00:00Z", finished="2026-11-26T00:01:00Z",
            mode="auto", tier="emulator", bundle="autoland-Clock-1",
            findings=({"rule_id": "hint-bar-geometry", "shot": "0001.xml", "measured": "[0,600][640,680]", "expected": "bottom-pinned"},),
        )
        self.assertTrue(repair.repairable(emu_rec))
        emu_brief = repair.repair_brief("Clock", self.repo_path, emu_rec)
        self.assertIn("hint-bar-geometry", emu_brief)
        self.assertIn("0001.xml", emu_brief)
        self.assertIn("autoland-Clock-1", emu_brief)

        rev_rec = dataclasses.replace(
            emu_rec,
            id="Clock-rev",
            tier="review",
            note="Timer.kt: broken Back key",
            findings=(
                {"severity": "blocker", "file": "Timer.kt", "summary": "broken Back key"},
                {"severity": "minor", "file": "Style.kt", "summary": "minor style nit"},
            ),
        )
        self.assertTrue(repair.repairable(rev_rec))
        rev_brief = repair.repair_brief("Clock", self.repo_path, rev_rec)
        self.assertIn("Timer.kt", rev_brief)
        self.assertIn("broken Back key", rev_brief)
        self.assertNotIn("minor style nit", rev_brief)

        # Crash finding in Tier 3 appends logcat.txt tail
        import appstate
        old_runs = appstate.RUNS_DIR
        appstate.RUNS_DIR = self.dir / "runs"
        try:
            bdir = appstate.RUNS_DIR / "autoland-Clock-crash"
            bdir.mkdir(parents=True, exist_ok=True)
            (bdir / "logcat.txt").write_text("E AndroidRuntime: NullPointerException at ClockApp.kt:42\n", encoding="utf-8")
            crash_rec = dataclasses.replace(
                emu_rec,
                bundle="autoland-Clock-crash",
                findings=({"rule_id": "no-crash-or-anr", "shot": "logcat.txt", "measured": "FATAL", "expected": "0"},),
            )
            self.assertIn("ClockApp.kt:42", repair.repair_brief("Clock", self.repo_path, crash_rec))
        finally:
            appstate.RUNS_DIR = old_runs

        for non_rep_status in ("held", "exhausted", "infra_failed", "discarded"):
            self.assertFalse(repair.repairable(dataclasses.replace(emu_rec, status=non_rep_status)))
