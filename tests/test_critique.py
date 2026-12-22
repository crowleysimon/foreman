import dataclasses
import json
import tempfile
import unittest
from pathlib import Path

import appstate
import critique
import harness
import proposals
from fake_opencode import FakeOpenCode
from opencode_client import Client, ServiceInfo

MODEL = {"providerID": "deepseek", "id": "deepseek-flash"}


class CritiqueTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._real_c = critique.CRITIQUE_DIR
        critique.CRITIQUE_DIR = self.dir / "critiques"
        self._real_p = proposals.PROPOSALS_DIR
        proposals.PROPOSALS_DIR = self.dir / "proposals"
        self.runs = self.dir / "runs"
        # A complete bundle: proposals.validate resolves every ref through
        # bundle.read_bundle, so a bare shots directory is not enough, and the
        # bundle's app must match the repo the critique is for.
        harness.write_bundle_at(self.runs / "run-1", app="Clock")
        self.fake = FakeOpenCode()
        url = self.fake.start()
        self.client = Client(ServiceInfo(url=url, password="test-pw"))

    def tearDown(self):
        self.fake.stop()
        critique.CRITIQUE_DIR = self._real_c
        proposals.PROPOSALS_DIR = self._real_p

    def start(self):
        return critique.start("Clock", Path("/tmp/Clock"), "run-1",
                              ["0001-home.png"], {"Home": 1}, self.client,
                              MODEL,
                              critique.CRITIQUE_PERMISSIONS(Path("/tmp/Clock")))

    def test_start_creates_a_session_and_prompts_the_brief(self):
        c = self.start()
        self.assertEqual(c.status, "running")
        brief = self.fake.prompts(c.session_id)[0]
        self.assertIn("run-1", brief)
        self.assertIn("0001-home.png", brief)
        self.assertIn(str(critique.inbox_path(c)), brief)
        self.assertIn("0 to 8", brief)
        self.assertIn("guidelines.md", brief)
        self.assertIn("VERIFY EVERY PROPOSAL", brief)
        self.assertIn("no swipe", brief.lower())
        self.assertIn("Qin F25", brief)
        self.assertIn("D-pad", brief)

    def test_start_carries_the_measured_model_and_permissions(self):
        """The spike measured the model; permissions must be read-only and
        scoped to the app repo, guidelines, inbox dir, and bundle dir with
        explicit shell deny and without ~/Development/*."""
        orig_runs = appstate.RUNS_DIR
        appstate.RUNS_DIR = self.runs
        try:
            c = self.start()
            session = self.fake.state.sessions[c.session_id]
            self.assertEqual(session["model"], MODEL)
            perms = session["create_permissions"]
            expected = appstate.read_only_permissions(
                Path("/tmp/Clock"),
                extra_dirs=(critique.inbox_path(c).parent, appstate.RUNS_DIR / "run-1"),
            )
            self.assertEqual(perms, expected)
            self.assertNotIn(appstate.development_permission(), perms)
            self.assertIn({"action": "shell", "resource": "*", "effect": "deny"}, perms)
            self.assertFalse(
                any(r.get("action") == "shell" and r.get("effect") == "allow" for r in perms),
                f"critique must not grant shell access: {perms}",
            )
            ext = {r["resource"] for r in perms if r.get("action") == "external_directory"}
            self.assertIn(str(Path("/tmp/Clock") / "*"), ext)
            self.assertIn(str(appstate.guidelines_path().parent / "*"), ext)
            self.assertIn(str(critique.inbox_path(c).parent / "*"), ext)
            self.assertIn(str((appstate.RUNS_DIR / "run-1") / "*"), ext)
            actions = {r["action"] for r in perms if r.get("effect") == "allow"}
            self.assertTrue({"read", "glob", "grep"}.issubset(actions))
            brief = self.fake.prompts(c.session_id)[0]
            self.assertIn(str(appstate.RUNS_DIR / "run-1"), brief)
        finally:
            appstate.RUNS_DIR = orig_runs

    def test_restart_queued_scopes_out_of_tree_inbox_and_bundle_dirs(self):
        orig_runs = appstate.RUNS_DIR
        appstate.RUNS_DIR = self.runs
        try:
            queued = critique.Critique(
                id="Clock-queued-1",
                repo="Clock",
                session_id="",
                status="queued",
                note="",
                question=None,
                started="2026-12-22T00:00:00Z",
                bundle="run-1",
            )
            critique.save(queued)
            restarted = critique.restart_queued(
                queued,
                Path("/tmp/Clock"),
                ["0001-home.png"],
                {"Home": 1},
                self.client,
                MODEL,
                critique.CRITIQUE_PERMISSIONS(Path("/tmp/Clock")),
            )
            perms = self.fake.state.sessions[restarted.session_id]["create_permissions"]
            expected = appstate.read_only_permissions(
                Path("/tmp/Clock"),
                extra_dirs=(critique.inbox_path(restarted).parent, appstate.RUNS_DIR / "run-1"),
            )
            self.assertEqual(perms, expected)
            self.assertIn({"action": "shell", "resource": "*", "effect": "deny"}, perms)
            self.assertIn(str(appstate.RUNS_DIR / "run-1"), self.fake.prompts(restarted.session_id)[0])
        finally:
            appstate.RUNS_DIR = orig_runs

    def test_the_brief_lists_recent_denials(self):
        """Constraint 8's loop: what the human rejected must reach the next
        critique, or the same suggestions come back reworded."""
        from proposals import Proposal, Ref, make_id
        p = Proposal(id=make_id("Clock", "Make the tabs bold"), repo="Clock",
                     title="Make the tabs bold",
                     argument="the tabs are not bold",
                     refs=(Ref("run-1", "0001-home.png"),), source="critique",
                     priority="S3", status="denied",
                     deny_reason="bold everywhere is not the family style",
                     updated="2026-10-04T00:00:00Z")
        proposals.save("Clock", [p])
        c = self.start()
        brief = self.fake.prompts(c.session_id)[0]
        self.assertIn("Already rejected", brief)
        self.assertIn("Make the tabs bold", brief)
        self.assertIn("bold everywhere is not the family style", brief)

    def test_the_brief_lists_open_and_approved_proposals(self):
        from proposals import Proposal, Ref, make_id
        p_open = Proposal(
            id=make_id("Clock", "Fix timer lap order"), repo="Clock",
            title="Fix timer lap order", argument="oldest first",
            refs=(Ref("run-1", "0001-home.png"),), source="critique",
            priority="S2", status="open", updated="2026-10-05T00:00:00Z",
        )
        p_app = Proposal(
            id=make_id("Clock", "Add OK Back hint"), repo="Clock",
            title="Add OK Back hint", argument="already approved",
            refs=(Ref("run-1", "0001-home.png"),), source="critique",
            priority="S2", status="approved", updated="2026-10-05T00:00:00Z",
        )
        proposals.save("Clock", [p_open, p_app])
        c = self.start()
        brief = self.fake.prompts(c.session_id)[0]
        self.assertIn("Already open proposals", brief)
        self.assertIn("Fix timer lap order", brief)
        self.assertIn("Recently approved", brief)
        self.assertIn("Add OK Back hint", brief)

    def test_at_most_ten_denials_reach_the_brief(self):
        from proposals import Proposal, Ref, make_id
        items = [Proposal(id=make_id("Clock", f"Suggestion {i}"), repo="Clock",
                          title=f"Suggestion {i}", argument="x",
                          refs=(Ref("run-1", "0001-home.png"),), source="critique",
                          priority="S3", status="denied", deny_reason=f"reason {i}",
                          updated=f"2026-10-04T00:00:{i:02d}Z")
                 for i in range(11)]
        proposals.save("Clock", items)
        c = self.start()
        brief = self.fake.prompts(c.session_id)[0]
        self.assertIn("Suggestion 10", brief)      # newest first
        self.assertNotIn("Suggestion 0", brief)    # eleventh is capped away

    def test_poll_parks_on_a_question(self):
        c = self.start()
        self.fake.ask(c.session_id, "Which screen?")
        c2 = critique.poll(c, self.client)
        self.assertEqual(c2.status, "parked")
        self.assertEqual(c2.question["title"], "Which screen?")

    def test_poll_done_when_idle_and_the_inbox_exists(self):
        c = self.start()
        inbox = critique.inbox_path(c)
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.write_text("[]")
        self.fake.turn(c.session_id)
        c2 = critique.poll(c, self.client)
        self.assertEqual(c2.status, "done")

    def test_poll_failed_when_idle_without_the_inbox(self):
        c = self.start()
        self.fake.turn(c.session_id)
        c2 = critique.poll(c, self.client)
        self.assertEqual(c2.status, "failed")
        self.assertIn("inbox", c2.note.lower())

    def test_an_outage_pauses_rather_than_fails(self):
        c = self.start()
        dead = Client(ServiceInfo(url="http://127.0.0.1:1", password="x"), timeout=1.0)
        c2 = critique.poll(c, dead)
        self.assertEqual(c2.status, "running", "an outage is not a verdict")

    def test_a_service_error_fails_the_critique(self):
        """A non-2xx answer is a verdict; only an unreachable service pauses."""
        c = self.start()
        ghost = dataclasses.replace(c, session_id="ses_ghost")
        c2 = critique.poll(ghost, self.client)
        self.assertEqual(c2.status, "failed")
        self.assertIn("poll failed", c2.note)

    def test_ingest_validates_merges_and_moves_the_file(self):
        c = self.start()
        inbox = critique.inbox_path(c)
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.write_text(json.dumps([{
            "title": "Raise contrast", "argument": "why",
            "refs": [{"run_id": "run-1", "shot": "0001-home.png"}],
            "priority": "S2"}]))
        self.fake.turn(c.session_id)
        critique.poll(c, self.client)
        critique.ingest_all(self.runs)
        self.assertIn("1", critique.load(c.id).note)
        self.assertEqual(len(proposals.load("Clock")), 1)
        self.assertFalse(inbox.exists())

    def test_ingest_accepts_more_than_eight_proposals(self):
        """The old cap of 8 dropped a whole critique: a run with more than 8
        good ideas -- 9 here -- must land every one."""
        c = self.start()
        inbox = critique.inbox_path(c)
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.write_text(json.dumps([
            {"title": f"Raise contrast {n}", "argument": "why",
             "refs": [{"run_id": "run-1", "shot": "0001-home.png"}],
             "priority": "S2"}
            for n in range(9)]))
        self.fake.turn(c.session_id)
        critique.poll(c, self.client)
        critique.ingest_all(self.runs)
        got = critique.load(c.id)
        self.assertEqual(got.status, "done")
        self.assertIn("ingested 9", got.note)
        self.assertEqual(len(proposals.load("Clock")), 9)
        self.assertFalse(inbox.exists())

    def test_ingest_accepts_the_runaway_guard_boundary(self):
        """40 is accepted: the gate is a runaway guard, not a contract the
        brief has to match."""
        c = self.start()
        inbox = critique.inbox_path(c)
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.write_text(json.dumps([
            {"title": f"Raise contrast {n}", "argument": "why",
             "refs": [{"run_id": "run-1", "shot": "0001-home.png"}],
             "priority": "S2"}
            for n in range(40)]))
        self.fake.turn(c.session_id)
        critique.poll(c, self.client)
        critique.ingest_all(self.runs)
        self.assertEqual(len(proposals.load("Clock")), 40)

    def test_ingest_marks_a_malformed_file_failed_and_keeps_it(self):
        c = self.start()
        inbox = critique.inbox_path(c)
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.write_text("{not json")
        self.fake.turn(c.session_id)
        critique.poll(c, self.client)
        critique.ingest_all(self.runs)
        got = critique.load(c.id)
        self.assertEqual(got.status, "failed")
        self.assertIn(inbox.name, got.note)
        self.assertTrue(inbox.exists())

    def test_ingest_rejects_a_runaway_inbox(self):
        """One over the guard (41) fails the file whole, for inspection."""
        c = self.start()
        inbox = critique.inbox_path(c)
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.write_text(json.dumps([
            {"title": f"Raise contrast {n}", "argument": "why",
             "refs": [{"run_id": "run-1", "shot": "0001-home.png"}],
             "priority": "S2"}
            for n in range(41)]))
        self.fake.turn(c.session_id)
        critique.poll(c, self.client)
        critique.ingest_all(self.runs)
        got = critique.load(c.id)
        self.assertEqual(got.status, "failed")
        self.assertIn("40", got.note)
        self.assertTrue(inbox.exists(), "the over-long file stays for inspection")
        self.assertEqual(proposals.load("Clock"), [])

    def test_a_bad_ref_fails_ingestion_without_merging_anything(self):
        """One invalid proposal must abort the whole file: partial ingest is
        forbidden, and the file stays for inspection."""
        c = self.start()
        inbox = critique.inbox_path(c)
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.write_text(json.dumps([
            {"title": "Good", "argument": "why",
             "refs": [{"run_id": "run-1", "shot": "0001-home.png"}],
             "priority": "S2"},
            {"title": "Bad", "argument": "why",
             "refs": [{"run_id": "run-1", "shot": "9999-nope.png"}],
             "priority": "S2"}]))
        self.fake.turn(c.session_id)
        critique.poll(c, self.client)
        critique.ingest_all(self.runs)
        got = critique.load(c.id)
        self.assertEqual(got.status, "failed")
        self.assertIn(inbox.name, got.note)
        self.assertEqual(proposals.load("Clock"), [])
        self.assertTrue(inbox.exists())

    def test_active_for_refuses_a_second_critique(self):
        self.start()
        self.assertIsNotNone(critique.active_for("Clock"))

    def test_load_all_skips_a_corrupt_record_and_load_still_raises(self):
        c = self.start()
        bad = critique.CRITIQUE_DIR / "bad.json"
        bad.write_text("{not json")
        (critique.CRITIQUE_DIR / "dir.json").mkdir()   # a directory, not a record
        good, bad_ids = critique.load_all()
        self.assertEqual([x.id for x in good], [c.id])
        self.assertEqual(bad_ids, ["bad", "dir"])
        with self.assertRaises(ValueError) as ctx:
            critique.load("bad")
        self.assertIn("bad.json", str(ctx.exception))

    def test_a_wrong_shaped_record_names_the_file(self):
        critique.CRITIQUE_DIR.mkdir(parents=True, exist_ok=True)
        (critique.CRITIQUE_DIR / "shape.json").write_text('{"id": "x"}')
        with self.assertRaises(ValueError) as ctx:
            critique.load("shape")
        self.assertIn("shape.json", str(ctx.exception))

    def test_tmp_leftovers_are_not_critiques(self):
        """Atomic-write leftovers are dotfiles; they must not list as records."""
        c = self.start()
        (critique.CRITIQUE_DIR / ".tmp-x.json").write_text("{}")
        self.assertEqual(critique.list_critiques(), [c.id])

    def test_start_raises_while_restart_queued_requeues_on_create_failover(self):
        import model_pool
        import opencode_client

        orig_state = model_pool.STATE_PATH
        model_pool.STATE_PATH = self.dir / "mp.json"
        try:
            class _FailCreateClient:
                def create_session(self, *args, **kwargs):
                    raise opencode_client.ServiceError(429, "rate limit")

            free_model = {"providerID": "opencode", "id": "f1"}
            with self.assertRaises(opencode_client.ServiceError):
                critique.start(
                    "Clock", Path("/tmp/Clock"), "run-1", ["0001-home.png"], {"Home": 1},
                    _FailCreateClient(), free_model, [], model_tier="free",
                )
            self.assertTrue(model_pool.is_cooling_down("opencode/f1"))

            model_pool.clear_cooldown()
            queued = critique.Critique(
                id="Clock-q-fail", repo="Clock", session_id="", status="queued",
                note="", question=None, started="2026-12-22T00:00:00Z", bundle="run-1",
            )
            critique.save(queued)
            out = critique.restart_queued(
                queued, Path("/tmp/Clock"), ["0001-home.png"], {"Home": 1},
                _FailCreateClient(), free_model, [], model_tier="free",
            )
            self.assertEqual(out.status, "queued")
            self.assertEqual(out.failover_count, 1)
            self.assertEqual(out.tried_free, ("opencode/f1",))
            self.assertEqual(out.error_kind, "rate_limit")
            self.assertTrue(model_pool.is_cooling_down("opencode/f1"))
        finally:
            model_pool.STATE_PATH = orig_state
