import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import plans
import runner


def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True,
                   capture_output=True)


class _PlansTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.state = Path(tempfile.mkdtemp())
        self._old_state = plans.STATE_DIR
        plans.STATE_DIR = self.state
        plans.invalidate_cache()

    def tearDown(self):
        plans.STATE_DIR = self._old_state
        plans.invalidate_cache()


class PlanTaskScanTest(_PlansTest):
    def setUp(self):
        super().setUp()
        self.plans = self.root / "docs" / "superpowers" / "plans"
        self.plans.mkdir(parents=True)
        self.doc = self.plans / "2026-01-01-x.md"
        self.doc.write_text(
            "# Plan\n\n"
            "### Task 1: Skeleton and theme\n"
            "The body explains the task.\n\n"
            "- [ ] **Step 1: Write the failing test**\n"
            "  It must fail for the right reason.\n"
            "- [x] **Step 2: Add the theme**\n\n"
            "### Task 2: Domain helpers\n"
            "- [x] **Step 1: Write the tests**\n"
            "- [x] **Step 2: Implement the helpers**\n",
            encoding="utf-8")

    def test_scans_heading_tasks_and_reads_steps_for_done(self):
        items = plans.scan(self.root, "R")
        pt = [i for i in items if i.kind == "plan_task"]
        self.assertEqual([i.title for i in pt],
                         ["Skeleton and theme", "Domain helpers"])
        open_item, done_item = pt
        self.assertFalse(open_item.done)
        self.assertTrue(done_item.done)
        self.assertTrue(open_item.dispatchable)
        self.assertEqual(open_item.source_path,
                         "docs/superpowers/plans/2026-01-01-x.md")
        self.assertEqual(open_item.line_no, 3)
        self.assertIn("The body explains the task.", open_item.detail)
        self.assertIn("Write the failing test", open_item.detail)
        self.assertIn("It must fail for the right reason.", open_item.detail)

    def test_a_task_with_no_step_checkboxes_stays_open(self):
        self.doc.write_text(
            "### Task 3: Nothing ticked\n"
            "Prose only, no steps yet.\n", encoding="utf-8")
        pt = [i for i in plans.scan(self.root, "R") if i.kind == "plan_task"]
        self.assertEqual(len(pt), 1)
        self.assertFalse(pt[0].done)

    def test_a_checkbox_inside_fenced_code_is_not_a_step(self):
        self.doc.write_text(
            "### Task 4: Code sample\n"
            "```\n"
            "- [x] this is sample text, not a step\n"
            "```\n", encoding="utf-8")
        pt = [i for i in plans.scan(self.root, "R") if i.kind == "plan_task"]
        self.assertEqual(len(pt), 1)
        self.assertFalse(pt[0].done)

    def test_id_is_stable_when_lines_above_move(self):
        before = next(i for i in plans.scan(self.root, "R")
                      if i.kind == "plan_task")
        self.doc.write_text("# Plan\n\nMore intro.\n\n" + self.doc.read_text(),
                            encoding="utf-8")
        after = next(i for i in plans.scan(self.root, "R")
                     if i.kind == "plan_task")
        self.assertEqual(before.id, after.id)
        self.assertNotEqual(before.line_no, after.line_no)

    def test_ids_do_not_collide_for_duplicate_titles(self):
        self.doc.write_text(
            "### Task 1: Same\n- [ ] Step\n\n"
            "### Task 2: Same\n- [ ] Step\n", encoding="utf-8")
        ids = {i.id for i in plans.scan(self.root, "R")
               if i.kind == "plan_task"}
        self.assertEqual(len(ids), 2)


class HandoverScanTest(_PlansTest):
    def setUp(self):
        super().setUp()
        self.doc = self.root / "HANDOVER.md"

    def test_scans_bullets_with_continuation_and_checked_state(self):
        self.doc.write_text(
            "# H\n\n## Leftovers\n\n"
            "- first thing\n"
            "  continued on the next line\n"
            "- [x] already handled\n"
            "\n## Other\n- nope\n", encoding="utf-8")
        ho = [i for i in plans.scan(self.root, "R")
              if i.kind == "handover_leftover"]
        self.assertEqual(len(ho), 2)
        first = ho[0]
        self.assertEqual(first.title, "first thing")
        self.assertIn("continued on the next line", first.detail)
        self.assertFalse(first.done)
        self.assertFalse(first.dispatchable)
        self.assertTrue(ho[1].done)

    def test_document_title_does_not_turn_the_whole_file_into_leftovers(self):
        self.doc.write_text(
            "# State and leftovers\n\n"
            "- an intro bullet, not a leftover\n\n"
            "## Known broken or missing\n\n"
            "- a real leftover\n", encoding="utf-8")
        ho = [i for i in plans.scan(self.root, "R")
              if i.kind == "handover_leftover"]
        self.assertEqual([i.title for i in ho], ["a real leftover"])

    def test_captures_bold_numbered_handover_paragraphs(self):
        self.doc.write_text(
            "# H\n\n## Known broken or missing\n\n"
            "**1. The first problem.** It has a continuation paragraph.\n\n"
            "**2. The second problem.** Another one.\n",
            encoding="utf-8")
        ho = [i for i in plans.scan(self.root, "R")
              if i.kind == "handover_leftover"]
        self.assertEqual([i.title for i in ho],
                         ["The first problem.", "The second problem."])
        self.assertIn("continuation paragraph", ho[0].detail)

    def test_does_not_descend_into_build_or_vendor_directories(self):
        build = self.root / "build" / "docs"
        build.mkdir(parents=True)
        (build / "HANDOVER.md").write_text(
            "## Leftovers\n- generated noise\n", encoding="utf-8")
        self.assertEqual([i for i in plans.scan(self.root, "R")
                          if i.kind == "handover_leftover"], [])


class ChecklistScanTest(_PlansTest):
    def setUp(self):
        super().setUp()
        (self.root / "docs" / "testing").mkdir(parents=True)
        self.doc = self.root / "docs" / "testing" / "manual-device-checklist.md"
        self.doc.write_text(
            "## Sec\n- [ ] item one\n- [x] item two\n", encoding="utf-8")

    def test_scans_checklist(self):
        cl = [i for i in plans.scan(self.root, "R") if i.kind == "checklist"]
        self.assertEqual(len(cl), 2)
        done = {i.detail: i.done for i in cl}
        self.assertFalse(done["item one"])
        self.assertTrue(done["item two"])

    def test_reads_the_legacy_overlay_without_rewriting_it(self):
        legacy = self.root / ".checklist-state.json"
        legacy.write_text(json.dumps({"item one": True}), encoding="utf-8")
        before = legacy.read_text(encoding="utf-8")
        cl = next(i for i in plans.scan(self.root, "R")
                  if i.kind == "checklist" and i.detail == "item one")
        self.assertTrue(cl.done)
        self.assertEqual(legacy.read_text(encoding="utf-8"), before)

    def test_overlay_is_written_to_foreman_not_the_app_repo(self):
        cl = next(i for i in plans.scan(self.root, "R")
                  if i.kind == "checklist" and i.detail == "item one")
        plans.mark_done(self.root, cl.id, plans.scan(self.root, "R"), True)
        self.assertFalse((self.root / ".checklist-state.json").exists())
        self.assertTrue(list(self.state.glob("*.json")))
        cl2 = next(i for i in plans.scan(self.root, "R")
                   if i.kind == "checklist" and i.detail == "item one")
        self.assertTrue(cl2.done)

    def test_toggle_does_not_dirty_a_git_repo(self):
        _git(self.root, "init", "-q", "-b", "main")
        _git(self.root, "config", "user.email", "t@t")
        _git(self.root, "config", "user.name", "t")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "init")
        cl = next(i for i in plans.scan(self.root, "R")
                  if i.kind == "checklist" and i.detail == "item one")
        plans.mark_done(self.root, cl.id, plans.scan(self.root, "R"), True)
        status = subprocess.run(["git", "-C", str(self.root), "status",
                                 "--porcelain"], capture_output=True, text=True)
        self.assertEqual(status.stdout.strip(), "")
        pre = runner.check_preconditions("R", self.root)
        self.assertTrue(pre.clean_tree)


class MarkDoneTest(_PlansTest):
    def setUp(self):
        super().setUp()
        (self.root / "docs" / "superpowers" / "plans").mkdir(parents=True)
        (self.root / "docs" / "superpowers" / "plans" / "p.md").write_text(
            "### Task 1: Foo\n- [ ] Step one\n", encoding="utf-8")

    def test_mark_done_plan_task_and_undo(self):
        items = plans.scan(self.root, "R")
        iid = items[0].id
        self.assertTrue(plans.mark_done(self.root, iid, items, True))
        self.assertTrue(plans.scan(self.root, "R")[0].done)
        self.assertTrue(plans.mark_done(self.root, iid,
                                        plans.scan(self.root, "R"), False))
        self.assertFalse(plans.scan(self.root, "R")[0].done)
        self.assertFalse((self.root / ".plans-dismissed.json").exists())

    def test_unknown_item_is_not_reported_as_written(self):
        self.assertFalse(plans.mark_done(self.root, "plan:nope", [], True))


class _FakeRegistry:
    def __init__(self, apps):
        self.apps = apps

    def names(self):
        return tuple(sorted(self.apps))

    def path(self, name):
        return self.apps[name]


class ScanAllTest(_PlansTest):
    def test_pseudo_apps_are_visible_but_never_actionable(self):
        app = Path(tempfile.mkdtemp())
        family = Path(tempfile.mkdtemp())
        foreman = Path(tempfile.mkdtemp())
        for root in (app, family, foreman):
            (root / "docs" / "superpowers" / "plans").mkdir(parents=True)
            (root / "docs" / "superpowers" / "plans" / "p.md").write_text(
                "### Task 1: Work\n- [ ] Step\n", encoding="utf-8")
        out = plans.scan_all(_FakeRegistry({"App": app}),
                             pseudo={"family": family, "foreman": foreman})
        self.assertEqual(set(out), {"App", "family", "foreman"})
        self.assertTrue(out["App"][0].dispatchable)
        for name in ("family", "foreman"):
            self.assertFalse(out[name][0].dispatchable)
            self.assertFalse(out[name][0].triageable)

    def test_cache_serves_the_last_scan_until_invalidated(self):
        app = Path(tempfile.mkdtemp())
        (app / "docs" / "superpowers" / "plans").mkdir(parents=True)
        doc = app / "docs" / "superpowers" / "plans" / "p.md"
        doc.write_text("### Task 1: One\n- [ ] Step\n", encoding="utf-8")
        reg = _FakeRegistry({"App": app})
        self.assertEqual(len(plans.scan_all_cached(reg)["App"]), 1)
        doc.write_text("### Task 1: One\n- [ ] Step\n\n"
                       "### Task 2: Two\n- [ ] Step\n", encoding="utf-8")
        self.assertEqual(len(plans.scan_all_cached(reg)["App"]), 1)
        plans.invalidate_cache()
        self.assertEqual(len(plans.scan_all_cached(reg)["App"]), 2)
