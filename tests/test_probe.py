import dataclasses
import json
import tempfile
import unittest
from pathlib import Path

import appstate
import harness
import plans
import probe
from bundle import read_bundle
from fake_opencode import FakeOpenCode
from opencode_client import Client, ServiceError, ServiceInfo

MODEL = {"providerID": "deepseek", "id": "deepseek-flash"}

NAV = """\
@Composable fun HomeScreen() {}
@Composable fun SettingsScreen() {}
@Composable fun A() {}
@Composable fun B() {}
fun nav() = when (r) {
  Screen.Home -> HomeScreen()
  Screen.Settings -> SettingsScreen()
  Screen.Maybe -> if (dark) A() else B()
}
"""


def app_with_nav(root: Path) -> Path:
    """An app root whose Kotlin sits where sweep's nav reader looks:
    app/src/main/java/**. The same fixture shape as test_roam's."""
    src = root / "app" / "src" / "main" / "java"
    src.mkdir(parents=True)
    (src / "App.kt").write_text(NAV, encoding="utf-8")
    return root


class ProbeTest(unittest.TestCase):
    """The probe session: one device exploration, one evidence bundle.

    Constraint 7: the probe is a sensor with a notepad. It never writes to an
    app, it only writes a run bundle, and a human judges the bundle in Review.
    """

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._probes = probe.PROBES_DIR
        probe.PROBES_DIR = self.dir / "probes"
        self._runs = appstate.RUNS_DIR
        appstate.RUNS_DIR = self.dir / "runs"
        self._plans_state = plans.STATE_DIR
        plans.STATE_DIR = self.dir / "plans_state"
        plans.invalidate_cache()
        self.out = appstate.RUNS_DIR / "probe-Clock-1"
        self.fake = FakeOpenCode()
        url = self.fake.start()
        self.client = Client(ServiceInfo(url=url, password="test-pw"))

    def tearDown(self):
        self.fake.stop()
        probe.PROBES_DIR = self._probes
        appstate.RUNS_DIR = self._runs
        plans.STATE_DIR = self._plans_state
        plans.invalidate_cache()

    def start(self):
        return probe.start("Clock", "QIN25-1", self.client, MODEL, self.out,
                           self.dir / "Clock", "com.crowleysimon.clock.debug",
                           "abc1234+dirty")

    def test_start_prompts_the_brief_naming_the_device_and_the_limits(self):
        p = self.start()
        self.assertEqual(p.status, "running")
        self.assertEqual(p.app, "Clock")
        self.assertEqual(p.bundle, "probe-Clock-1")
        self.assertEqual(p.build_sha, "abc1234+dirty")
        brief = self.fake.prompts(p.session_id)[0]
        self.assertIn("QIN25-1", brief)
        self.assertIn(appstate.ADB_DEFAULT, brief)
        self.assertIn(str(self.out), brief)
        self.assertIn("walkctl.py", brief)
        self.assertIn("com.crowleysimon.clock.debug", brief)
        self.assertIn("abc1234+dirty", brief)
        self.assertNotIn("find the app", brief.lower())
        for action in ("init", "press", "type", "capture", "--dark", "finish",
                       "logcat", "dumpsys"):
            self.assertIn(action, brief)
        for forbidden in ("install", "uninstall", "setting", "clear"):
            self.assertIn(forbidden, brief.lower())
        self.assertIn("edit", brief.lower())
        self.assertIn(str(self.dir / "Clock"), brief)
        self.assertIn("read-only", brief.lower())

    def test_start_records_build_sha_and_invalid_bundle_sets_error_kind(self):
        p = self.start()
        self.assertEqual(p.build_sha, "abc1234+dirty")
        self.fake.turn(p.session_id)
        p2 = probe.poll(p, self.client)
        self.assertEqual(p2.status, "failed")
        self.assertEqual(p2.error_kind, "invalid_bundle")
        self.assertTrue(bool(p2.finished))

    def test_start_carries_the_model_and_the_permissions(self):
        p = self.start()
        session = self.fake.state.sessions[p.session_id]
        self.assertEqual(session["model"], MODEL)
        self.assertEqual(
            session["create_permissions"],
            appstate.probe_permissions(
                self.dir / "Clock",
                self.out,
                adb_bin=appstate.ADB_DEFAULT,
                serial="QIN25-1",
                debug_pkg="com.crowleysimon.clock.debug",
                allow_grant=False,
            ),
        )

    def test_the_permissions_scope_shell_to_walkctl_and_external_dirs_to_repo_and_walk_dir(self):
        app = self.dir / "Clock"
        perms = probe.PROBE_PERMISSIONS(
            app,
            self.out,
            adb_bin=appstate.ADB_DEFAULT,
            serial="QIN25-1",
            debug_pkg="com.crowleysimon.clock.debug",
            allow_grant=False,
        )
        self.assertEqual(
            perms,
            appstate.probe_permissions(
                app,
                self.out,
                adb_bin=appstate.ADB_DEFAULT,
                serial="QIN25-1",
                debug_pkg="com.crowleysimon.clock.debug",
                allow_grant=False,
            ),
        )
        self.assertNotIn(appstate.development_permission(), perms)
        self.assertFalse(any(r.get("action") == "shell" and r.get("effect") == "deny" for r in perms))
        shell_rules = [r for r in perms if r.get("action") == "shell" and r.get("effect") == "allow"]
        self.assertTrue(shell_rules)
        self.assertFalse(any(r.get("resource") == "*" for r in shell_rules))
        shell_res = {r.get("resource", "") for r in shell_rules}
        self.assertTrue(any("walkctl.py" in res for res in shell_res))
        self.assertIn(f"{appstate.ADB_DEFAULT} -s QIN25-1 shell logcat -d*", shell_res)
        self.assertIn(f"{appstate.ADB_DEFAULT} -s QIN25-1 shell dumpsys *", shell_res)
        self.assertFalse(any("pm grant" in res or "appops set" in res for res in shell_res))
        ext = {r["resource"] for r in perms if r.get("action") == "external_directory"}
        self.assertEqual(
            ext,
            {
                str(app / "*"),
                str(appstate.guidelines_path().parent / "*"),
                str(self.out / "*"),
            },
        )
        actions = {r["action"] for r in perms if r.get("effect") == "allow"}
        self.assertTrue({"read", "glob", "grep"}.issubset(actions))

    def test_no_session_type_grants_the_whole_development_tree(self):
        import critique
        import dispatch
        import repair
        wt = self.dir / "wt"
        for rules in (
            appstate.coding_permissions(wt),
            dispatch.PERMISSIONS,
            repair.REPAIR_PERMISSIONS,
            critique.CRITIQUE_PERMISSIONS(Path("/tmp/Clock")),
            probe.PROBE_PERMISSIONS(Path("/tmp/Clock")),
        ):
            self.assertNotIn(appstate.development_permission(), rules)

    def test_poll_parks_on_a_question(self):
        p = self.start()
        self.fake.ask(p.session_id, "Which screen?")
        p2 = probe.poll(p, self.client)
        self.assertEqual(p2.status, "parked")
        self.assertEqual(p2.question["title"], "Which screen?")

    def test_poll_done_when_idle_and_a_valid_bundle_exists(self):
        p = self.start()
        harness.build_sample(self.out, app="Clock", source="probe")
        self.fake.turn(p.session_id)
        p2 = probe.poll(p, self.client)
        self.assertEqual(p2.status, "done", p2.note)

    def test_poll_failed_when_idle_without_the_bundle(self):
        p = self.start()
        self.fake.turn(p.session_id)
        p2 = probe.poll(p, self.client)
        self.assertEqual(p2.status, "failed")
        self.assertIn("meta.json", p2.note,
                      "the failure must name what is missing")

    def test_an_outage_pauses_rather_than_fails(self):
        p = self.start()
        dead = Client(ServiceInfo(url="http://127.0.0.1:1", password="x"),
                      timeout=1.0)
        p2 = probe.poll(p, dead)
        self.assertEqual(p2.status, "running", "an outage is not a verdict")

    def test_a_service_error_fails_the_probe(self):
        """A non-2xx answer is a verdict; only an unreachable service pauses."""
        p = self.start()
        ghost = dataclasses.replace(p, session_id="ses_ghost")
        p2 = probe.poll(ghost, self.client)
        self.assertEqual(p2.status, "failed")
        self.assertIn("poll failed", p2.note)

    def test_a_transient_404_on_the_park_endpoints_is_not_a_verdict(self):
        """The service answered SessionNotFound for /form and /permission in a
        transient window while the session was alive; only a 404 on the
        session's messages (a truly vanished session) is a verdict."""
        p = self.start()
        inner = self.client

        class FlakyPark:
            def forms(self, sid, ok404=False):
                if not ok404:
                    raise ServiceError(404, '{"_tag": "SessionNotFound"}')
                return []

            def permissions(self, sid, ok404=False):
                if not ok404:
                    raise ServiceError(404, '{"_tag": "SessionNotFound"}')
                return []

            def messages(self, sid):
                return inner.messages(sid)

        p2 = probe.poll(p, FlakyPark())
        self.assertEqual(p2.status, "running", p2.note)

    def test_active_for_refuses_a_second_probe(self):
        self.start()
        self.assertIsNotNone(probe.active_for("Clock"))
        self.assertIsNone(probe.active_for("Weather"))

    def test_load_all_skips_a_corrupt_record_and_load_still_raises(self):
        p = self.start()
        bad = probe.PROBES_DIR / "bad.json"
        bad.write_text("{not json")
        good, bad_ids = probe.load_all()
        self.assertEqual([x.id for x in good], [p.id])
        self.assertEqual(bad_ids, ["bad"])
        with self.assertRaises(ValueError) as ctx:
            probe.load("bad")
        self.assertIn("bad.json", str(ctx.exception))

    # ---- findings' missing tests ----------------------------------------

    def test_the_adb_path_is_the_shared_default(self):
        """probe.py and foreman.py's --adb share one default constant, so a
        machine with adb elsewhere changes it in one place."""
        from unittest.mock import patch
        with patch.object(appstate, "ADB_DEFAULT", "/opt/android/adb",
                          create=True):
            brief = probe.probe_brief("Clock", "QIN25-1", self.out,
                                      self.dir / "Clock",
                                      "com.crowleysimon.clock.debug", "abc1234")
        self.assertIn("/opt/android/adb", brief)

    def test_the_brief_carries_the_unticked_checklist_items_as_targets(self):
        """Step 4: the app's own device checklist is the probe's target list.
        The unticked items appear in the brief, in order; a ticked item is
        not a target. Without this the probe samples 'one to six interesting
        states' -- arbitrary, shallow, and not coverage.
        """
        app = self.dir / "Clock"
        checklist = app / "docs" / "testing" / "manual-device-checklist.md"
        checklist.parent.mkdir(parents=True)
        checklist.write_text(
            "# Device checklist\n"
            "\n"
            "- [x] the launch screen shows the tabs\n"
            "- [ ] Left/Right cycles the tabs and wraps\n"
            "- [ ] Back erases the timer field\n",
            encoding="utf-8")
        brief = probe.probe_brief("Clock", "QIN25-1", self.out, app,
                                  "com.crowleysimon.clock.debug", "abc1234")
        self.assertIn("Left/Right cycles the tabs and wraps", brief)
        self.assertIn("Back erases the timer field", brief)
        self.assertLess(brief.index("Left/Right cycles the tabs and wraps"),
                        brief.index("Back erases the timer field"))
        self.assertNotIn("the launch screen shows the tabs", brief)
        self.assertIn(str(checklist), brief)

    def test_unchecked_items_join_wrapped_lines_and_drop_sub_notes(self):
        """The parser behind the targets: an item's plain wrapped
        continuation is part of the target (Clock's items all wrap), a
        nested `- **PARTIAL**` note is status rather than a target, and both
        `[x]` spellings are already verified, never targets.
        """
        md = ("## Wave 1\n"
              "- [x] verified on the device\n"
              "- [ ] the timer field remembers its last duration\n"
              "      across a relaunch, per the wave note\n"
              "  - **PARTIAL**: only the custom path was exercised\n"
              "- [X] also verified\n")
        self.assertEqual(probe.unchecked_items(md),
                         ("the timer field remembers its last duration "
                          "across a relaunch, per the wave note",))

    def test_an_item_ends_at_a_blank_line_or_a_top_level_bullet(self):
        """The family's files run items directly against headings, prose and
        ticked bullets; an item that swallowed the next line would publish a
        target nobody can act on."""
        md = ("- [ ] item one\n"
              "- [x] a ticked top-level bullet\n"
              "- **a narrative bullet**\n"
              "- [ ] item two\n"
              "\n"
              "Prose after a blank line.\n"
              "- [ ] item three\n")
        self.assertEqual(probe.unchecked_items(md),
                         ("item one", "item two", "item three"))

    def test_a_nested_unticked_checkbox_is_its_own_item(self):
        """A nested `- [ ]` names its own target; its parent's text must not
        absorb it."""
        md = ("- [ ] parent item\n"
              "  - [ ] nested item\n")
        self.assertEqual(probe.unchecked_items(md),
                         ("parent item", "nested item"))

    def test_the_brief_falls_back_to_declared_routes_when_nothing_is_unticked(self):
        """No unticked checklist item: the app's declared nav routes are the
        flows to drive, and the brief names them -- the probe must not
        silently go back to sampling.
        """
        app = app_with_nav(self.dir / "Clock")
        checklist = app / "docs" / "testing" / "manual-device-checklist.md"
        checklist.parent.mkdir(parents=True)
        checklist.write_text("- [x] everything walked\n", encoding="utf-8")
        brief = probe.probe_brief("Clock", "QIN25-1", self.out, app,
                                  "com.crowleysimon.clock.debug", "abc1234")
        self.assertIn("Home", brief)
        self.assertIn("Settings", brief)

    def test_the_brief_falls_back_to_declared_routes_without_a_checklist(self):
        app = app_with_nav(self.dir / "Clock")
        brief = probe.probe_brief("Clock", "QIN25-1", self.out, app,
                                  "com.crowleysimon.clock.debug", "abc1234")
        self.assertIn("Home", brief)
        self.assertIn("Settings", brief)

    def test_the_checklist_wins_over_the_declared_routes(self):
        """All eight apps carry both a nav `when` and a checklist: the
        checklist is the target source, and the routes voice stays out of
        the brief while any item is unticked."""
        app = app_with_nav(self.dir / "Clock")
        checklist = app / "docs" / "testing" / "manual-device-checklist.md"
        checklist.parent.mkdir(parents=True)
        checklist.write_text("- [ ] Down enters the timer list\n",
                             encoding="utf-8")
        brief = probe.probe_brief("Clock", "QIN25-1", self.out, app,
                                  "com.crowleysimon.clock.debug", "abc1234")
        self.assertIn("Down enters the timer list", brief)
        self.assertNotIn("declared nav routes", brief)

    def test_the_brief_carries_unresolved_routes_too(self):
        """A route the nav reader refuses to resolve still EXISTS as a
        declared route, and it is exactly where odd states hide; it is a
        flow target too, so the brief must not silently drop it. (The
        reader's "unresolved" is about which composable, not whether the
        route is declared.)"""
        app = app_with_nav(self.dir / "Clock")
        brief = probe.probe_brief("Clock", "QIN25-1", self.out, app,
                                  "com.crowleysimon.clock.debug", "abc1234")
        self.assertIn("Maybe", brief)

    def test_the_second_checklist_name_is_read_when_it_is_the_only_one(self):
        """Four apps keep their list at docs/device-checklist.md; the
        reader must find it under that name."""
        app = self.dir / "Clock"
        checklist = app / "docs" / "device-checklist.md"
        checklist.parent.mkdir(parents=True)
        checklist.write_text("- [ ] a held key dismisses the ring once\n",
                             encoding="utf-8")
        brief = probe.probe_brief("Clock", "QIN25-1", self.out, app,
                                  "com.crowleysimon.clock.debug", "abc1234")
        self.assertIn("a held key dismisses the ring once", brief)
        self.assertIn(str(checklist), brief)

    def test_a_ticked_first_checklist_falls_through_to_the_second_name(self):
        """Both names can coexist during a rename: a first file with nothing
        unticked must not shadow the second file's real targets -- else an
        app mid-migration silently probes routes instead of its pending
        items."""
        app = app_with_nav(self.dir / "Clock")
        first = app / "docs" / "testing" / "manual-device-checklist.md"
        first.parent.mkdir(parents=True)
        first.write_text("- [x] all walked here\n", encoding="utf-8")
        second = app / "docs" / "device-checklist.md"
        second.write_text("- [ ] the Remind screen shows the current reminder\n",
                          encoding="utf-8")
        brief = probe.probe_brief("Clock", "QIN25-1", self.out, app,
                                  "com.crowleysimon.clock.debug", "abc1234")
        self.assertIn("the Remind screen shows the current reminder", brief)
        self.assertIn(str(second), brief)

    def test_the_first_checklist_with_unticked_items_wins(self):
        app = self.dir / "Clock"
        first = app / "docs" / "testing" / "manual-device-checklist.md"
        first.parent.mkdir(parents=True)
        first.write_text("- [ ] the guidelines checklist is the one\n",
                         encoding="utf-8")
        second = app / "docs" / "device-checklist.md"
        second.write_text("- [ ] the old checklist name\n", encoding="utf-8")
        brief = probe.probe_brief("Clock", "QIN25-1", self.out, app,
                                  "com.crowleysimon.clock.debug", "abc1234")
        self.assertIn("the guidelines checklist is the one", brief)
        self.assertNotIn("the old checklist name", brief)

    def test_the_brief_with_neither_target_source_asks_for_a_screen_walk(self):
        """No unticked item and no declared route: the brief still has a
        target voice -- the screens themselves -- and the wording must not
        claim there is no checklist when one merely has nothing unticked."""
        app = self.dir / "Clock"
        checklist = app / "docs" / "testing" / "manual-device-checklist.md"
        checklist.parent.mkdir(parents=True)
        checklist.write_text("- [x] all walked\n", encoding="utf-8")
        brief = probe.probe_brief("Clock", "QIN25-1", self.out, app,
                                  "com.crowleysimon.clock.debug", "abc1234")
        self.assertIn("walk it from its first screen", brief)
        self.assertNotIn("no device checklist", brief)

    def test_the_brief_requires_a_state_and_names_the_stop_without_a_six_shot_cap(self):
        """The completion gate needs at least one state, so the brief must
        require one -- and the arbitrary 'one to six' cap is gone: the
        targets bound the walk, with a wall-clock stop as the only limit.
        """
        p = self.start()
        brief = self.fake.prompts(p.session_id)[0]
        self.assertIn("at least one", brief)
        self.assertNotIn("one to six", brief)
        self.assertIn(f"about {probe.PROBE_BUDGET_MIN} minutes", brief)

    def test_a_prompt_failure_fails_the_probe(self):
        def dead_prompt(session_id, text):
            raise ServiceError(500, "prompt refused")
        self.client.prompt = dead_prompt
        p = self.start()
        self.assertEqual(p.status, "failed")
        self.assertIn("prompt failed", p.note)

    def test_a_brief_that_cannot_be_built_fails_the_probe_not_the_caller(self):
        """A broken checklist must not escape probe.start after the record
        was saved running -- that leaves a wedged 'running' probe blocking
        every later probe of the app. It fails the probe, named."""
        app = self.dir / "Clock"
        checklist = app / "docs" / "testing" / "manual-device-checklist.md"
        checklist.parent.mkdir(parents=True)
        checklist.write_bytes(b"\xff\xfe- [ ] broken bytes")
        p = probe.start("Clock", "QIN25-1", self.client, MODEL, self.out,
                        app, "com.crowleysimon.clock.debug", "abc1234+dirty")
        self.assertEqual(p.status, "failed")
        self.assertIn("prompt failed", p.note)
        self.assertIsNone(probe.active_for("Clock"))

    def test_active_for_frees_after_done(self):
        p = self.start()
        harness.build_sample(self.out, app="Clock", source="probe")
        self.fake.turn(p.session_id)
        self.assertEqual(probe.poll(p, self.client).status, "done")
        self.assertIsNone(probe.active_for("Clock"),
                          "a done probe no longer owns the app")

    def test_active_for_frees_after_failure(self):
        p = self.start()
        self.fake.turn(p.session_id)          # idle with no bundle: failed
        self.assertEqual(probe.poll(p, self.client).status, "failed")
        self.assertIsNone(probe.active_for("Clock"),
                          "a failed probe no longer owns the app")

    def test_poll_fails_when_the_bundle_source_is_not_probe(self):
        p = self.start()
        harness.build_sample(self.out, app="Clock", source="human")
        self.fake.turn(p.session_id)
        p2 = probe.poll(p, self.client)
        self.assertEqual(p2.status, "failed")
        self.assertIn("human", p2.note)
        self.assertIn("probe", p2.note)

    def test_poll_fails_when_the_bundle_app_is_another_app(self):
        p = self.start()
        harness.build_sample(self.out, app="Weather", source="probe")
        self.fake.turn(p.session_id)
        p2 = probe.poll(p, self.client)
        self.assertEqual(p2.status, "failed")
        self.assertIn("Weather", p2.note)
        self.assertIn("Clock", p2.note)

    def test_brief_instructs_dual_mode_capture(self):
        brief = probe.probe_brief("Clock", "QIN25-1", self.out,
                                  self.dir / "Clock",
                                  "com.crowleysimon.clock.debug", "abc1234")
        self.assertIn("walkctl.py capture", brief)
        self.assertIn("--dark", brief)
        self.assertIn("light and dark", brief.lower())

    def test_the_briefs_literal_output_round_trips(self):
        """The files exactly as probe_brief tells the agent to write them:
        the single `Probe` route, the extra route-map key, schema 1, notes."""
        out = self.out
        (out / "shots").mkdir(parents=True)
        for name in ("0001-home-light.png", "0001-home-dark.png",
                    "0002-search-light.png", "0002-search-dark.png"):
            (out / "shots" / name).write_bytes(harness.PNG_1PX)
        (out / "keys.ndjson").write_text(
            json.dumps({"t": 1.0, "keyCode": 20, "repeatCount": 0,
                        "route": "Probe"}) + "\n", encoding="utf-8")
        (out / "notes.json").write_text(
            json.dumps({"0001-home-light.png": "the keypad focus ring is invisible",
                         "0001-home-dark.png": "the keypad focus ring is invisible",
                         "0002-search-light.png": "typing pauses playback",
                         "0002-search-dark.png": "typing pauses playback"}),
            encoding="utf-8")
        (out / "shots" / "routes.json").write_text(
            json.dumps({"shots": {"0001-home-light.png": "Probe",
                                  "0001-home-dark.png": "Probe",
                                  "0002-search-light.png": "Probe",
                                  "0002-search-dark.png": "Probe"}}),
            encoding="utf-8")
        (out / "route-map.json").write_text(
            json.dumps({"routes": ["Probe"], "Probe": 2}),
            encoding="utf-8")
        (out / "meta.json").write_text(
            json.dumps({"app": "Clock", "build_sha": "1.2.3",
                        "device": "QIN25-1", "source": "probe",
                        "started": "2026-10-05T10:00:00Z",
                        "duration_s": 30.0, "schema": 1}),
            encoding="utf-8")
        (out / "logcat.txt").write_text("", encoding="utf-8")
        b = read_bundle(out)
        self.assertEqual(b.meta.source, "probe")
        self.assertEqual([s.route for s in b.shots], ["Probe", "Probe", "Probe", "Probe"])
        self.assertEqual(b.notes,
                         {"0001-home-light.png": "the keypad focus ring is invisible",
                           "0001-home-dark.png": "the keypad focus ring is invisible",
                           "0002-search-light.png": "typing pauses playback",
                           "0002-search-dark.png": "typing pauses playback"})

    # ---- automated checklist verification -------------------------------

    def test_brief_includes_plan_ids_and_checklist_results_instructions(self):
        app = self.dir / "Clock"
        checklist = app / "docs" / "testing" / "manual-device-checklist.md"
        checklist.parent.mkdir(parents=True)
        checklist.write_text(
            "## Keypad\n"
            "- [ ] Left/Right cycles tabs\n"
            "- [ ] Back closes modal\n",
            encoding="utf-8")
        plan_items = plans.scan_checklists(app, "Clock")
        self.assertEqual(len(plan_items), 2)
        brief = probe.probe_brief("Clock", "QIN25-1", self.out, app,
                                  "com.crowleysimon.clock.debug", "abc1234")
        self.assertIn("checklist-results.json", brief)
        self.assertIn(f"[{plan_items[0].id}]", brief)
        self.assertIn(f"[{plan_items[1].id}]", brief)

    def test_poll_applies_checklist_results_and_marks_only_passed_items_done(self):
        app = self.dir / "Clock"
        checklist = app / "docs" / "testing" / "manual-device-checklist.md"
        checklist.parent.mkdir(parents=True)
        original_md = (
            "## Keypad\n"
            "- [ ] Left/Right cycles tabs\n"
            "- [ ] Back closes modal\n"
            "- [ ] Survives device reboot\n"
        )
        checklist.write_text(original_md, encoding="utf-8")
        items = plans.scan_checklists(app, "Clock")
        self.assertEqual([it.done for it in items], [False, False, False])

        p = self.start()
        harness.build_sample(self.out, app="Clock", source="probe")
        (self.out / "checklist-results.json").write_text(json.dumps({
            items[0].id: {"status": "pass", "note": "verified on emulator"},
            items[1].id: {"status": "fail", "note": "modal stayed open"},
            items[2].id: {"status": "skip", "note": "requires real reboot"},
        }), encoding="utf-8")
        self.fake.turn(p.session_id)

        p2 = probe.poll(p, self.client, app_path=app)
        self.assertEqual(p2.status, "done", p2.note)
        self.assertIn("1 checklist item(s) marked done", p2.note)

        # Only the passed item is marked done in Foreman's plans_state
        after = plans.scan_checklists(app, "Clock")
        self.assertEqual([it.done for it in after], [True, False, False])
        # App repository markdown is untouched
        self.assertEqual(checklist.read_text(encoding="utf-8"), original_md)

    def test_probe_targets_excludes_items_already_marked_done_in_plans_state(self):
        app = self.dir / "Clock"
        checklist = app / "docs" / "testing" / "manual-device-checklist.md"
        checklist.parent.mkdir(parents=True)
        checklist.write_text(
            "## Keypad\n"
            "- [ ] Left/Right cycles tabs\n"
            "- [ ] Back closes modal\n",
            encoding="utf-8")
        items = plans.scan_checklists(app, "Clock")
        self.assertTrue(plans.mark_done(app, items[0].id, items, True))

        targets = probe.probe_targets(app, repo="Clock")
        self.assertEqual(targets.kind, "checklist")
        self.assertEqual(targets.items, ("Back closes modal",))
        self.assertEqual(targets.item_ids, (items[1].id,))

        # Without repo, raw markdown behavior is preserved
        raw_targets = probe.probe_targets(app)
        self.assertEqual(raw_targets.items,
                         ("Left/Right cycles tabs", "Back closes modal"))

    def test_apply_checklist_results_handles_missing_or_corrupt_json(self):
        app = self.dir / "Clock"
        app.mkdir(parents=True)
        p = self.start()
        # Missing file
        self.assertEqual(probe.apply_checklist_results(p, app),
                         {"passed": 0, "failed": 0, "skipped": 0, "marked": 0})
        # Corrupt JSON
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / "checklist-results.json").write_text("{bad json", encoding="utf-8")
        self.assertEqual(probe.apply_checklist_results(p, app),
                         {"passed": 0, "failed": 0, "skipped": 0, "marked": 0})
