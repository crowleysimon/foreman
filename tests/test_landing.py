import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import landing
from landing import Refusal
from proof import Step


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, check=True).stdout


def green(cmd, path):
    return Step(command=" ".join(cmd), exit_code=0, stdout="", stderr="",
                test_count=1, failures=0)


def red(cmd, path):
    return Step(command=" ".join(cmd), exit_code=1, stdout="", stderr="",
                test_count=1, failures=1)


def a_repo(root, base="main", subject="fix(R): t1"):
    repo = root / "R"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", base)
    git(repo, "config", "user.email", "t@t")
    git(repo, "config", "user.name", "t")
    (repo / "X.kt").write_text("one\n")
    git(repo, "add", "X.kt")
    git(repo, "commit", "-qm", "init")
    git(repo, "checkout", "-q", "-b", landing.WORK_BRANCH)
    (repo / "X.kt").write_text("two\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", subject)
    return repo


class PendingTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._land = landing.LANDINGS_DIR
        landing.LANDINGS_DIR = self.dir / "landings"

    def tearDown(self):
        landing.LANDINGS_DIR = self._land

    def test_base_prefers_main_then_master(self):
        repo = a_repo(self.dir)
        self.assertEqual(landing.base_branch(repo), "main")
        other = a_repo(self.dir / "second", base="master")
        self.assertEqual(landing.base_branch(other), "master")

    def test_pending_lists_branch_commits(self):
        repo = a_repo(self.dir)
        commits = landing.pending_commits(repo)
        self.assertEqual(len(commits), 1)
        self.assertIn("fix(R): t1", commits[0]["subject"])
        self.assertTrue(commits[0]["sha"])

    def test_a_pipe_in_the_subject_does_not_shift_the_fields(self):
        repo = a_repo(self.dir, subject="fix(R): a | b")
        commits = landing.pending_commits(repo)
        self.assertEqual(len(commits), 1)
        self.assertEqual(commits[0]["subject"], "fix(R): a | b")
        self.assertTrue(commits[0]["when"], commits[0])

    def test_no_branch_is_empty(self):
        repo = a_repo(self.dir)
        git(repo, "checkout", "-q", "main")
        git(repo, "branch", "-D", landing.WORK_BRANCH)
        self.assertEqual(landing.pending_commits(repo), [])

    def test_has_branch_reads_packed_and_loose_refs_without_git(self):
        repo = a_repo(self.dir)
        git(repo, "pack-refs", "--all")
        with patch.object(landing.subprocess, "run",
                          side_effect=AssertionError("git must not run")):
            self.assertTrue(landing._has_branch(repo, landing.WORK_BRANCH))
            self.assertTrue(landing._has_branch(repo, "main"))
            self.assertFalse(landing._has_branch(repo, "missing"))

    def test_has_branch_falls_back_to_git_for_a_gitfile_worktree(self):
        repo = a_repo(self.dir)
        real_git = self.dir / "actual-git-dir"
        (repo / ".git").rename(real_git)
        (repo / ".git").write_text(f"gitdir: {real_git}\n")
        self.assertTrue(landing._has_branch(repo, landing.WORK_BRANCH))

    def test_current_branch_reads_head_without_git(self):
        repo = a_repo(self.dir)
        with patch.object(landing.subprocess, "run",
                          side_effect=AssertionError("git must not run")):
            self.assertEqual(landing.current_branch(repo), landing.WORK_BRANCH)
        git(repo, "checkout", "-q", "main")
        with patch.object(landing.subprocess, "run",
                          side_effect=AssertionError("git must not run")):
            self.assertEqual(landing.current_branch(repo), "main")
        git(repo, "checkout", "-q", "--detach")
        with patch.object(landing.subprocess, "run",
                          side_effect=AssertionError("git must not run")):
            self.assertEqual(landing.current_branch(repo), "HEAD")

    def test_active_pending_commits_reuses_precomputed_commits(self):
        commits = [{"sha": "abc1234", "subject": "fix", "when": ""}]
        with patch.object(landing, "REVERTS_DIR", self.dir / "reverts"), \
                patch.object(landing, "pending_commits",
                             side_effect=AssertionError("git must not run")):
            self.assertEqual(
                landing.active_pending_commits("R", self.dir / "R", commits),
                commits,
            )

    def test_status_for_never_raises(self):
        repo = a_repo(self.dir)
        got = landing.status_for(repo)
        self.assertEqual(got["base"], "main")
        self.assertEqual(len(got["commits"]), 1)
        self.assertFalse(got["dirty"])


class LandTest(unittest.TestCase):
    def setUp(self):
        import fieldnotes
        import sweepbridge
        import state as sweep_state
        self.dir = Path(tempfile.mkdtemp())
        self._land = landing.LANDINGS_DIR
        landing.LANDINGS_DIR = self.dir / "landings"
        self._fieldnotes = fieldnotes
        self._fn = fieldnotes.FIELD_NOTES_DIR
        fieldnotes.FIELD_NOTES_DIR = self.dir / "field_notes"
        self._sweep_state = sweep_state
        self._locks = sweep_state.LOCKS_DIR
        sweep_state.LOCKS_DIR = self.dir / "locks"

    def tearDown(self):
        landing.LANDINGS_DIR = self._land
        self._fieldnotes.FIELD_NOTES_DIR = self._fn
        self._sweep_state.LOCKS_DIR = self._locks

    def test_fast_forward_lands_gates_and_deletes_the_branch(self):
        repo = a_repo(self.dir)
        out = landing.land("R", repo, green)
        self.assertEqual(out.status, "passed")
        self.assertTrue(out.gate["passed"])
        self.assertEqual(out.post, git(repo, "rev-parse", "--short", "main").strip())
        self.assertEqual(git(repo, "branch", "--list", landing.WORK_BRANCH), "")
        self.assertIn("two", (repo / "X.kt").read_text())
        self.assertEqual(git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip(), "main")

    def test_a_moved_base_is_merged_not_forced(self):
        repo = a_repo(self.dir)
        git(repo, "checkout", "-q", "main")
        (repo / "Y.kt").write_text("other\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "unrelated main work")
        git(repo, "checkout", "-q", landing.WORK_BRANCH)
        out = landing.land("R", repo, green)
        self.assertEqual(out.status, "passed")
        self.assertIn("other", (repo / "Y.kt").read_text())
        self.assertIn("two", (repo / "X.kt").read_text())

    def test_a_failed_gate_rolls_the_base_back_and_keeps_the_fixes(self):
        import runner
        repo = a_repo(self.dir)
        pre = git(repo, "rev-parse", "main").strip()
        out = landing.land("R", repo, red)
        wt = runner.worktree_path("R")
        try:
            self.assertEqual(out.status, "failed")
            self.assertIn("gate", out.note.lower())
            self.assertEqual(git(repo, "rev-parse", "main").strip(), pre)
            self.assertEqual(git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                             "main")
            self.assertEqual(git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                             landing.WORK_BRANCH)
            self.assertEqual(len(landing.pending_commits(repo)), 1)
            self.assertIn("two", (wt / "X.kt").read_text())
            self.assertEqual(git(wt, "status", "--porcelain"), "")
            self.assertEqual(git(repo, "status", "--porcelain"), "")
        finally:
            runner.cleanup_worktree("R", repo)

    def test_a_conflict_aborts_and_changes_nothing(self):
        import runner
        repo = a_repo(self.dir)
        git(repo, "checkout", "-q", "main")
        (repo / "X.kt").write_text("main version\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "conflicting main work")
        main_head = git(repo, "rev-parse", "main").strip()
        out = landing.land("R", repo, green)
        wt = runner.worktree_path("R")
        try:
            self.assertEqual(out.status, "failed")
            self.assertIn("conflict", out.note.lower())
            self.assertEqual(git(repo, "rev-parse", "main").strip(), main_head)
            self.assertEqual(git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                             "main")
            self.assertEqual(git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                             landing.WORK_BRANCH)
            self.assertEqual(len(landing.pending_commits(repo)), 1)
            self.assertIn("two", (wt / "X.kt").read_text())
            self.assertEqual(git(wt, "status", "--porcelain"), "")
            self.assertEqual(git(repo, "status", "--porcelain"), "")
        finally:
            runner.cleanup_worktree("R", repo)

    def test_a_dirty_tree_is_refused_before_anything_runs(self):
        repo = a_repo(self.dir)
        (repo / "X.kt").write_text("uncommitted\n")
        with self.assertRaises(Refusal) as ctx:
            landing.preconditions("R", repo)
        self.assertIn("clean", str(ctx.exception).lower())
        self.assertEqual((repo / "X.kt").read_text(), "uncommitted\n")

    def test_preconditions_reports_missing_work_branch_without_running_git(self):
        repo = a_repo(self.dir)
        git(repo, "checkout", "-q", "main")
        git(repo, "branch", "-D", landing.WORK_BRANCH)
        (repo / "leftover.txt").write_text("dirty\n")
        with patch.object(landing.subprocess, "run",
                          side_effect=AssertionError("git must not run")):
            with self.assertRaises(Refusal) as ctx:
                landing.preconditions("R", repo)
        self.assertIn(landing.WORK_BRANCH, str(ctx.exception))

    def test_nothing_pending_is_refused(self):
        repo = a_repo(self.dir)
        git(repo, "checkout", "-q", "main")
        git(repo, "merge", "--ff-only", landing.WORK_BRANCH)
        with self.assertRaises(Refusal) as ctx:
            landing.preconditions("R", repo)
        self.assertIn("nothing", str(ctx.exception).lower())

    def test_records_round_trip_and_latest_for(self):
        repo = a_repo(self.dir)
        out = landing.land("R", repo, green)
        self.assertEqual(landing.load(out.id), out)
        self.assertEqual(landing.latest_for("R").id, out.id)

    def test_latest_by_repo_is_newest_per_repo_and_skips_corrupt(self):
        def save(lid, repo, status):
            landing.save(landing.Landing(
                id=lid, repo=repo, base="main", from_branch="foreman/work",
                pre="a", post="", commits=(), status=status, note="",
                gate=None, started="2026-01-01T00:00:00Z", finished="",
            ))
        save("R-20260101T000000000000Z", "R", "passed")
        save("R-20260102T000000000000Z", "R", "failed")
        save("S-20260101T000000000000Z", "S", "passed")
        (landing.LANDINGS_DIR / "R-bad.json").write_text("{not json")
        got = landing.latest_by_repo()
        self.assertEqual(got["R"].id, "R-20260102T000000000000Z")
        self.assertEqual(got["S"].id, "S-20260101T000000000000Z")

    def _write_record(self, lid: str, **over) -> Path:
        raw = {
            "id": lid, "repo": "R", "base": "main",
            "from_branch": landing.WORK_BRANCH, "pre": "a", "post": "",
            "commits": [], "status": "running", "note": "", "gate": None,
            "started": "2026-10-05T00:00:00Z", "finished": "",
        }
        raw.update(over)
        landing.LANDINGS_DIR.mkdir(parents=True, exist_ok=True)
        path = landing.LANDINGS_DIR / f"{lid}.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        return path

    def test_a_wrong_typed_field_is_refused_and_names_the_file(self):
        path = self._write_record("bad", repo=7)
        with self.assertRaises(ValueError) as ctx:
            landing.load("bad")
        self.assertIn(str(path), str(ctx.exception))
        self.assertIn("repo", str(ctx.exception))

    def test_a_non_string_id_is_refused_and_names_the_file(self):
        path = self._write_record("bad-id", id=7)
        with self.assertRaises(ValueError) as ctx:
            landing.load("bad-id")
        self.assertIn(str(path), str(ctx.exception))
        self.assertIn("id", str(ctx.exception))

    def test_wrong_typed_commits_and_gate_are_refused(self):
        path = self._write_record("bad-commits", commits={})
        with self.assertRaises(ValueError) as ctx:
            landing.load("bad-commits")
        self.assertIn(str(path), str(ctx.exception))
        self.assertIn("commits", str(ctx.exception))
        path = self._write_record("bad-gate", gate=[])
        with self.assertRaises(ValueError) as ctx:
            landing.load("bad-gate")
        self.assertIn(str(path), str(ctx.exception))
        self.assertIn("gate", str(ctx.exception))

    def test_reconcile_restores_a_base_interrupted_mid_merge(self):
        repo = a_repo(self.dir)
        pre = git(repo, "rev-parse", "main").strip()
        rec = landing.new_record("R", "main", landing.WORK_BRANCH, pre,
                                 landing.pending_commits(repo))
        git(repo, "checkout", "-q", "main")
        git(repo, "merge", "--ff-only", landing.WORK_BRANCH)
        n = landing.reconcile_interrupted(lambda repo_name: repo)
        self.assertEqual(n, 1)
        self.assertEqual(landing.load(rec.id).status, "failed")
        self.assertEqual(git(repo, "rev-parse", "main").strip(), pre)
        self.assertEqual(git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                         landing.WORK_BRANCH)

    def test_reconcile_leaves_an_untouched_repo_alone(self):
        repo = a_repo(self.dir)
        pre = git(repo, "rev-parse", "main").strip()
        rec = landing.new_record("R", "main", landing.WORK_BRANCH, pre,
                                 landing.pending_commits(repo))
        landing.reconcile_interrupted(lambda repo_name: repo)
        self.assertEqual(git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                         landing.WORK_BRANCH)
        self.assertEqual(len(landing.pending_commits(repo)), 1)
        self.assertEqual(landing.load(rec.id).status, "failed")

    def test_reconcile_does_not_reset_when_the_work_branch_is_gone(self):
        """A stale record whose fixes are already merged must never have its
        base reset, even when the recorded from-branch still exists."""
        repo = a_repo(self.dir)
        pre = git(repo, "rev-parse", "main").strip()
        rec = landing.new_record("R", "main", "main", pre,
                                 landing.pending_commits(repo))
        git(repo, "checkout", "-q", "main")
        git(repo, "merge", "--ff-only", landing.WORK_BRANCH)
        merged = git(repo, "rev-parse", "main").strip()
        git(repo, "branch", "-D", landing.WORK_BRANCH)
        landing.reconcile_interrupted(lambda repo_name: repo)
        self.assertEqual(git(repo, "rev-parse", "main").strip(), merged)
        self.assertEqual(landing.load(rec.id).status, "failed")

    def test_reconcile_leaves_a_merged_base_when_the_branch_is_gone(self):
        """The success path deletes foreman/work only after its merge is in
        the base. A crash between those two steps leaves a `running` record
        with no branch; resetting the base then would destroy the landed
        fixes, which is what this test forbids."""
        repo = a_repo(self.dir)
        pre = git(repo, "rev-parse", "main").strip()
        rec = landing.new_record("R", "main", landing.WORK_BRANCH, pre,
                                 landing.pending_commits(repo))
        git(repo, "checkout", "-q", "main")
        git(repo, "merge", "--ff-only", landing.WORK_BRANCH)
        merged = git(repo, "rev-parse", "main").strip()
        git(repo, "branch", "-D", landing.WORK_BRANCH)
        n = landing.reconcile_interrupted(lambda repo_name: repo)
        self.assertEqual(n, 1)
        self.assertEqual(git(repo, "rev-parse", "main").strip(), merged,
                         "the merged base must be left where it is")
        self.assertIn("two", (repo / "X.kt").read_text())
        got = landing.load(rec.id)
        self.assertEqual(got.status, "failed")
        self.assertIn("left as found", got.note)


class RevertTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._land = landing.LANDINGS_DIR
        self._rev = landing.REVERTS_DIR
        landing.LANDINGS_DIR = self.dir / "landings"
        landing.REVERTS_DIR = self.dir / "reverts"

    def tearDown(self):
        landing.LANDINGS_DIR = self._land
        landing.REVERTS_DIR = self._rev

    def test_revert_restores_the_file_and_records_on_the_work_branch(self):
        import runner
        repo = a_repo(self.dir)
        sha = landing.pending_commits(repo)[0]["sha"]
        git(repo, "checkout", "-q", "main")   # the caller need not be on work
        r = landing.revert_commit("R", repo, sha)
        wt = runner.worktree_path("R")
        try:
            self.assertEqual(r.status, "reverted")
            self.assertEqual(r.repo, "R")
            self.assertEqual(r.sha, sha)
            self.assertEqual(r.subject, "fix(R): t1")
            self.assertEqual(r.note, "")
            self.assertTrue(r.id)
            self.assertTrue(r.at)
            self.assertEqual((wt / "X.kt").read_text(), "one\n",
                             "the fix's change is undone in the worktree")
            self.assertEqual(
                r.revert_sha,
                git(repo, "rev-parse", "--short", landing.WORK_BRANCH).strip(),
                "the appended revert commit is recorded on the discard")
            self.assertEqual(git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                             "main", "primary checkout stays on main")
            self.assertEqual(git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                             landing.WORK_BRANCH)
            self.assertEqual(git(wt, "status", "--porcelain"), "")
            self.assertEqual(git(repo, "status", "--porcelain"), "")
            self.assertEqual(landing.load_revert(r.id), r)
            self.assertEqual(landing.list_reverts(), [r.id])
            self.assertEqual(landing.reverted_shas("R"), {sha})
            self.assertEqual(landing.reverted_revert_shas("R"), {r.revert_sha})
            subjects = [c["subject"] for c in landing.pending_commits(repo)]
            self.assertTrue(any(s.startswith("Revert") for s in subjects), subjects)
        finally:
            runner.cleanup_worktree("R", repo)

    def test_a_conflicting_revert_aborts_clean_and_records_failed(self):
        import runner
        repo = a_repo(self.dir)
        first = landing.pending_commits(repo)[0]["sha"]
        (repo / "X.kt").write_text("three\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "fix(R): t2")
        head = git(repo, "rev-parse", landing.WORK_BRANCH).strip()
        r = landing.revert_commit("R", repo, first)
        wt = runner.worktree_path("R")
        try:
            self.assertEqual(r.status, "failed")
            self.assertIn("conflict", r.note.lower())
            self.assertEqual(r.revert_sha, "",
                             "a failed revert wrote no machinery commit")
            self.assertEqual(git(wt, "status", "--porcelain"), "",
                             "the half-done revert is aborted, "
                             "not left in the tree")
            self.assertEqual(
                git(repo, "rev-parse", landing.WORK_BRANCH).strip(), head)
            self.assertEqual((wt / "X.kt").read_text(), "three\n")
            self.assertEqual(landing.load_revert(r.id), r)
            self.assertEqual(landing.reverted_shas("R"), set(),
                             "a failed revert must not hide the commit")
        finally:
            runner.cleanup_worktree("R", repo)

    def test_a_stuck_abort_is_named_in_the_failed_note(self):
        import runner
        repo = a_repo(self.dir)
        first = landing.pending_commits(repo)[0]["sha"]
        (repo / "X.kt").write_text("three\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "fix(R): t2")
        real_run = subprocess.run

        def stuck_abort(args, **kwargs):
            if "--abort" in args:
                return subprocess.CompletedProcess(args, 1)
            return real_run(args, **kwargs)

        from unittest.mock import patch
        with patch.object(landing.subprocess, "run", stuck_abort):
            r = landing.revert_commit("R", repo, first)
        wt = runner.worktree_path("R")
        try:
            self.assertEqual(r.status, "failed", "the status does not change")
            self.assertIn("tree left mid-conflict", r.note)
            self.assertIn("conflict", r.note.lower())
            self.assertNotEqual(git(wt, "status", "--porcelain"), "")
            self.assertEqual(landing.load_revert(r.id), r)
        finally:
            runner.cleanup_worktree("R", repo)

    def test_a_commit_that_is_not_pending_is_refused_before_any_write(self):
        repo = a_repo(self.dir)
        with self.assertRaises(Refusal) as ctx:
            landing.revert_commit("R", repo, "deadbeef")
        self.assertIn("not a pending fix", str(ctx.exception))
        self.assertEqual(landing.list_reverts(), [])
        self.assertEqual((repo / "X.kt").read_text(), "two\n")

    def test_a_reverted_sha_is_refused_before_anything_runs(self):
        repo = a_repo(self.dir)
        sha = landing.pending_commits(repo)[0]["sha"]
        self.assertEqual(landing.revert_commit("R", repo, sha).status,
                         "reverted")
        head = git(repo, "rev-parse", landing.WORK_BRANCH).strip()
        with self.assertRaises(Refusal) as ctx:
            landing.revert_commit("R", repo, sha)
        self.assertIn("already discarded", str(ctx.exception))
        self.assertEqual(git(repo, "rev-parse", landing.WORK_BRANCH).strip(),
                         head)
        reverts = [c for c in landing.pending_commits(repo)
                   if c["subject"].startswith("Revert")]
        self.assertEqual(len(reverts), 1, "a double discard must not revert "
                         "the revert and re-apply the fix")

    def test_the_appended_revert_commit_is_refused_as_discardable(self):
        repo = a_repo(self.dir)
        sha = landing.pending_commits(repo)[0]["sha"]
        r = landing.revert_commit("R", repo, sha)
        self.assertTrue(r.revert_sha)
        with self.assertRaises(Refusal) as ctx:
            landing.revert_commit("R", repo, r.revert_sha)
        self.assertIn("discard commit", str(ctx.exception))
        self.assertEqual((repo / "X.kt").read_text(), "one\n")
        reverts = [c for c in landing.pending_commits(repo)
                   if c["subject"].startswith("Revert")]
        self.assertEqual(len(reverts), 1)

    def test_reverted_shas_skips_a_broken_record_instead_of_raising(self):
        landing.save_revert(landing.Revert(
            id="R-20261005T000000Z", repo="R", sha="aaaa", subject="s",
            status="reverted", note="", at="2026-10-05T00:00:00Z"))
        (landing.REVERTS_DIR / "R-broken.json").write_text("{not json",
                                                           encoding="utf-8")
        (landing.REVERTS_DIR / "R-dir.json").mkdir()
        self.assertEqual(landing.reverted_shas("R"), {"aaaa"})

    def test_a_path_that_is_not_a_git_repo_is_refused(self):
        plain = self.dir / "plain"
        plain.mkdir()
        with self.assertRaises(Refusal) as ctx:
            landing.revert_commit("R", plain, "deadbeef")
        self.assertIn("not a git repository", str(ctx.exception))

    def test_a_dirty_tree_is_refused_before_any_write(self):
        repo = a_repo(self.dir)
        sha = landing.pending_commits(repo)[0]["sha"]
        (repo / "X.kt").write_text("uncommitted\n")
        with self.assertRaises(Refusal) as ctx:
            landing.revert_commit("R", repo, sha)
        self.assertIn("clean", str(ctx.exception).lower())
        self.assertEqual(landing.list_reverts(), [])
        self.assertEqual((repo / "X.kt").read_text(), "uncommitted\n")

    def test_reverted_shas_returns_only_successes_for_the_named_repo(self):
        landing.save_revert(landing.Revert(
            id="R-20261005T000000Z", repo="R", sha="aaaa", subject="s",
            status="reverted", note="", at="2026-10-05T00:00:00Z"))
        landing.save_revert(landing.Revert(
            id="R-20261006T000000Z", repo="R", sha="bbbb", subject="s",
            status="failed", note="conflict", at="2026-10-06T00:00:00Z"))
        landing.save_revert(landing.Revert(
            id="S-20261007T000000Z", repo="S", sha="cccc", subject="s",
            status="reverted", note="", at="2026-10-07T00:00:00Z"))
        # The id prefix cannot separate R from R-2; the repo field must.
        landing.save_revert(landing.Revert(
            id="R-2-20261008T000000Z", repo="R-2", sha="dddd", subject="s",
            status="reverted", note="", at="2026-10-08T00:00:00Z"))
        self.assertEqual(landing.reverted_shas("R"), {"aaaa"})

    def test_list_reverts_skips_a_dotted_leftover_and_sorts_newest_first(self):
        landing.save_revert(landing.Revert(
            id="R-20261005T000000Z", repo="R", sha="aaaa", subject="s",
            status="reverted", note="", at="2026-10-05T00:00:00Z"))
        landing.save_revert(landing.Revert(
            id="R-20261006T000000Z", repo="R", sha="bbbb", subject="s",
            status="reverted", note="", at="2026-10-06T00:00:00Z"))
        (landing.REVERTS_DIR / ".tmp-half.json").write_text("{}",
                                                            encoding="utf-8")
        self.assertEqual(landing.list_reverts(),
                         ["R-20261006T000000Z", "R-20261005T000000Z"])

    def test_revert_commit_acquires_repo_lock_before_modifying_repo(self):
        import sweepbridge
        repo = a_repo(self.dir)
        sha = landing.pending_commits(repo)[0]["sha"]
        with patch.object(sweepbridge.RepoLock, "__enter__",
                          side_effect=BlockingIOError("locked")):
            with self.assertRaises(Refusal) as ctx:
                landing.revert_commit("R", repo, sha)
        self.assertIn("lock", str(ctx.exception).lower())
        self.assertEqual(landing.list_reverts(), [])
        self.assertEqual((repo / "X.kt").read_text(), "two\n")


class AutoLandAndUndoTest(unittest.TestCase):
    def setUp(self):
        import autoland_review
        import checker
        import emu_gate
        import fieldnotes
        import repair

        self.autoland_review = autoland_review
        self.checker = checker
        self.emu_gate = emu_gate
        self.fieldnotes = fieldnotes
        self.repair = repair

        self.dir = Path(tempfile.mkdtemp())
        self._land = landing.LANDINGS_DIR
        self._rev = landing.REVERTS_DIR
        self._fn = fieldnotes.FIELD_NOTES_DIR
        self._rep = repair.REPAIR_DIR
        landing.LANDINGS_DIR = self.dir / "landings"
        landing.REVERTS_DIR = self.dir / "reverts"
        fieldnotes.FIELD_NOTES_DIR = self.dir / "field_notes"
        repair.REPAIR_DIR = self.dir / "repairs"

    def tearDown(self):
        landing.LANDINGS_DIR = self._land
        landing.REVERTS_DIR = self._rev
        self.fieldnotes.FIELD_NOTES_DIR = self._fn
        self.repair.REPAIR_DIR = self._rep

    def _pass_emu(self, **kw):
        rep = self.checker.CheckReport(passed=True, findings=(), screens_checked=2)
        return self.emu_gate.EmuOutcome("passed", "autoland-R-1", rep, "2 screens verified")

    def _pass_review(self, **kw):
        return self.autoland_review.ReviewOutcome(
            status="pass",
            issues=(),
            significance_reason="",
            headline="Updated X.kt",
            what_changed="Changed X from one to two.",
            look_for_on_device=("Open home screen and check X",),
            note="Updated X.kt",
            review_id="R-rev-1",
        )

    def test_legacy_landing_record_loads_with_new_defaults(self):
        landing.LANDINGS_DIR.mkdir(parents=True, exist_ok=True)
        raw = {
            "id": "R-legacy", "repo": "R", "base": "main",
            "from_branch": landing.WORK_BRANCH, "pre": "aaa", "post": "bbb",
            "commits": [{"sha": "bbb", "subject": "fix", "when": "2026-10-05T00:00:00Z"}],
            "status": "passed", "note": "", "gate": None,
            "started": "2026-10-05T00:00:00Z", "finished": "2026-10-05T00:01:00Z",
        }
        (landing.LANDINGS_DIR / "R-legacy.json").write_text(json.dumps(raw), encoding="utf-8")
        loaded = landing.load("R-legacy")
        self.assertEqual(loaded.mode, "manual")
        self.assertEqual(loaded.undone_sha, "")
        self.assertEqual(loaded.findings, ())

    def test_autoland_passes_4_tiers_merges_writes_field_note_and_cleans(self):
        repo = a_repo(self.dir)
        cleaned = []
        out = landing.autoland(
            "R",
            repo,
            green,
            release_pkg="com.crowleysimon.r",
            client=None,
            model=None,
            emu_runner=self._pass_emu,
            review_runner=self._pass_review,
            clean_fn=lambda p, pkg: cleaned.append((Path(p), pkg)),
        )
        self.assertEqual(out.status, "passed")
        self.assertEqual(out.mode, "auto")
        self.assertEqual(out.bundle, "autoland-R-1")
        self.assertEqual(git(repo, "branch", "--list", landing.WORK_BRANCH), "")
        self.assertEqual((repo / "X.kt").read_text(), "two\n")
        fn = self.fieldnotes.load(out.id)
        self.assertEqual(fn.headline, "Updated X.kt")
        self.assertEqual(fn.bundle_id, "autoland-R-1")
        self.assertEqual(cleaned, [(repo, "com.crowleysimon.r")])

    def test_manual_land_writes_fallback_field_note_and_cleans(self):
        repo = a_repo(self.dir, subject="fix(R): manual fix")
        cleaned = []
        decs = ({"id": "R-aa1", "summary": "Kept helper private", "question": "Where?", "reasoning": "Local"},)
        out = landing.land("R", repo, green, decisions=decs, clean_fn=lambda p, pkg="": cleaned.append(Path(p)))
        self.assertEqual(out.status, "passed")
        fn = self.fieldnotes.load(out.id)
        self.assertEqual(fn.headline, "fix(R): manual fix")
        self.assertEqual(fn.decisions, decs)
        self.assertEqual(cleaned, [repo])

    def test_autoland_holds_on_significant_diff_until_approved_tip(self):
        repo = a_repo(self.dir)
        manifest = repo / "app" / "src" / "main" / "AndroidManifest.xml"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(
            '<manifest><uses-permission android:name="android.permission.INTERNET" /></manifest>\n',
            encoding="utf-8",
        )
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "feat: add internet")
        tip = landing.ref_sha(repo, landing.WORK_BRANCH, short=True)

        held = landing.autoland(
            "R",
            repo,
            green,
            release_pkg="com.crowleysimon.r",
            client=None,
            model=None,
            emu_runner=self._pass_emu,
            review_runner=self._pass_review,
            clean_fn=lambda p, pkg: None,
        )
        self.assertEqual(held.status, "held")
        self.assertEqual(held.tier, "significance")
        self.assertNotEqual(git(repo, "branch", "--list", landing.WORK_BRANCH), "")

        approved = landing.autoland(
            "R",
            repo,
            green,
            release_pkg="com.crowleysimon.r",
            client=None,
            model=None,
            approve_significant_tip=tip,
            emu_runner=self._pass_emu,
            review_runner=self._pass_review,
            clean_fn=lambda p, pkg: None,
        )
        self.assertEqual(approved.status, "passed")

    def test_autoland_repair_budget_exhausted_and_infra_failed_isolation(self):
        repo = a_repo(self.dir)
        commits = landing.active_pending_commits("R", repo)
        lineage = landing.lineage_for(commits)

        # Infra failure does not burn repair budget or trigger failed
        infra = landing.autoland(
            "R",
            repo,
            green,
            release_pkg="com.crowleysimon.r",
            client=None,
            model=None,
            emu_runner=lambda **kw: self.emu_gate.EmuOutcome("infra_failed", "", None, "emulator down"),
            review_runner=self._pass_review,
            clean_fn=lambda p, pkg: None,
        )
        self.assertEqual(infra.status, "infra_failed")

        # Emulator contract failure with 0 repairs -> status == "failed"
        bad_rep = self.checker.CheckReport(
            passed=False,
            findings=(self.checker.CheckFinding("hint-bar-geometry", "0001.xml", "[0,600][640,680]", "bottom"),),
            screens_checked=1,
        )
        fail1 = landing.autoland(
            "R",
            repo,
            green,
            release_pkg="com.crowleysimon.r",
            client=None,
            model=None,
            emu_runner=lambda **kw: self.emu_gate.EmuOutcome("failed", "autoland-R-b1", bad_rep, "hint-bar float"),
            review_runner=self._pass_review,
            clean_fn=lambda p, pkg: None,
        )
        self.assertEqual(fail1.status, "failed")
        self.assertEqual(fail1.tier, "emulator")
        self.assertEqual(len(fail1.findings), 1)

        # Record 2 repairs on this lineage -> next failure becomes "exhausted"
        for idx in (1, 2):
            self.repair.save(self.repair.Repair(
                id=f"R-rep-{idx}", repo="R", session_id=f"s{idx}", status="done",
                note="done", question=None, started=f"2026-11-26T0{idx}:00:00Z",
                landing=fail1.id, lineage_id=lineage,
            ))
        self.assertEqual(landing.repairs_used("R", lineage), 2)

        exhausted = landing.autoland(
            "R",
            repo,
            green,
            release_pkg="com.crowleysimon.r",
            client=None,
            model=None,
            emu_runner=lambda **kw: self.emu_gate.EmuOutcome("failed", "autoland-R-b2", bad_rep, "still broken"),
            review_runner=self._pass_review,
            clean_fn=lambda p, pkg: None,
        )
        self.assertEqual(exhausted.status, "exhausted")

        # Resetting lineage repairs restores budget to 0
        landing.reset_lineage_repairs("R", lineage)
        self.assertEqual(landing.repairs_used("R", lineage), 0)

    def test_discard_branch_deletes_work_branch_and_marks_landing_discarded(self):
        repo = a_repo(self.dir)
        rec = landing.new_record("R", "main", landing.WORK_BRANCH, landing.ref_sha(repo, "main"), landing.pending_commits(repo))
        landing.finish(rec, "held", "manifest permission changed")
        discarded_rec, active_shas = landing.discard_branch("R", repo)
        self.assertEqual(discarded_rec.status, "discarded")
        self.assertEqual(len(active_shas), 1)
        self.assertEqual(git(repo, "branch", "--list", landing.WORK_BRANCH), "")
        self.assertEqual(git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip(), "main")

    def test_undo_landing_reverts_on_main_gates_and_rolls_back_on_conflict_or_red_gate(self):
        repo = a_repo(self.dir)
        landed = landing.land("R", repo, green, clean_fn=lambda p, pkg="": None)
        self.assertEqual((repo / "X.kt").read_text(), "two\n")

        # If gate fails on undo, base resets back cleanly to landed post
        main_before = git(repo, "rev-parse", "main").strip()
        with self.assertRaises(Refusal):
            landing.undo_landing(landed.id, repo, red)
        self.assertEqual(git(repo, "rev-parse", "main").strip(), main_before)
        self.assertEqual((repo / "X.kt").read_text(), "two\n")

        # Passing gate completes undo and updates both Landing and FieldNote
        undone = landing.undo_landing(landed.id, repo, green, clean_fn=lambda p, pkg="": None)
        self.assertTrue(undone.undone_sha)
        self.assertEqual((repo / "X.kt").read_text(), "one\n")
        self.assertEqual(self.fieldnotes.load(landed.id).undone_sha, undone.undone_sha)

        # Conflicting later edit on main aborts revert cleanly
        repo2 = a_repo(self.dir / "sub")
        landed2 = landing.land("R", repo2, green, clean_fn=lambda p, pkg="": None)
        (repo2 / "X.kt").write_text("three\n")
        git(repo2, "add", "X.kt")
        git(repo2, "commit", "-qm", "later edit on X")
        head_after_later = git(repo2, "rev-parse", "main").strip()
        with self.assertRaises(Refusal) as ctx:
            landing.undo_landing(landed2.id, repo2, green)
        self.assertIn("conflict", str(ctx.exception).lower())
        self.assertEqual(git(repo2, "rev-parse", "main").strip(), head_after_later)
        self.assertEqual(git(repo2, "status", "--porcelain"), "")

    def test_undo_landing_after_conflict_repair_fast_forward_keeps_main_history(self):
        repo = a_repo(self.dir / "ff_merge")
        # Advance main independently so main != initial base
        git(repo, "checkout", "-q", "main")
        (repo / "MainKeep.kt").write_text("must survive undo\n")
        git(repo, "add", "MainKeep.kt")
        git(repo, "commit", "-qm", "main commit before repair")
        # Simulate conflict repair merging main into foreman/work (parent 1 = work, parent 2 = main)
        git(repo, "checkout", "-q", landing.WORK_BRANCH)
        git(repo, "merge", "--no-edit", "main")
        landed = landing.land("R", repo, green, clean_fn=lambda p, pkg="": None)
        self.assertEqual(landed.status, "passed")
        self.assertEqual((repo / "MainKeep.kt").read_text(), "must survive undo\n")
        self.assertEqual((repo / "X.kt").read_text(), "two\n")

        undone = landing.undo_landing(landed.id, repo, green, clean_fn=lambda p, pkg="": None)
        self.assertTrue(undone.undone_sha)
        # MainKeep.kt from main BEFORE landing MUST survive; X.kt from foreman/work MUST revert to one!
        self.assertEqual((repo / "MainKeep.kt").read_text(), "must survive undo\n")
        self.assertEqual((repo / "X.kt").read_text(), "one\n")

        # Also test when a second commit W2 sits on top of merge W on foreman/work
        repo_w2 = a_repo(self.dir / "ff_merge_w2")
        git(repo_w2, "checkout", "-q", "main")
        (repo_w2 / "MainKeep2.kt").write_text("keep2\n")
        git(repo_w2, "add", "MainKeep2.kt")
        git(repo_w2, "commit", "-qm", "main commit 2")
        git(repo_w2, "checkout", "-q", landing.WORK_BRANCH)
        git(repo_w2, "merge", "--no-edit", "main")
        (repo_w2 / "Extra.kt").write_text("extra\n")
        git(repo_w2, "add", "Extra.kt")
        git(repo_w2, "commit", "-qm", "post-merge fix")
        landed_w2 = landing.land("R", repo_w2, green, clean_fn=lambda p, pkg="": None)
        undone_w2 = landing.undo_landing(landed_w2.id, repo_w2, green, clean_fn=lambda p, pkg="": None)
        self.assertTrue(undone_w2.undone_sha)
        self.assertEqual((repo_w2 / "MainKeep2.kt").read_text(), "keep2\n")
        self.assertEqual((repo_w2 / "X.kt").read_text(), "one\n")
        self.assertFalse((repo_w2 / "Extra.kt").exists())

    def test_autoland_rejects_work_tree_mutated_during_tier3_or_tier4_and_honours_repolock(self):
        import runner
        import sweepbridge
        import state as sweep_state
        old_locks = sweep_state.LOCKS_DIR
        sweep_state.LOCKS_DIR = self.dir / "locks"
        repo = a_repo(self.dir / "tamper")
        try:
            def rogue_review(**kw):
                (Path(kw["repo_path"]) / "Rogue.kt").write_text("unverified\n")
                return self._pass_review(**kw)

            tampered = landing.autoland(
                "R", repo, green, release_pkg="com.crowleysimon.r", client=None, model=None,
                emu_runner=self._pass_emu, review_runner=rogue_review, clean_fn=lambda p, pkg: None,
            )
            wt = runner.worktree_path("R")
            self.assertEqual(tampered.status, "failed")
            self.assertFalse((wt / "Rogue.kt").exists())
            self.assertFalse((repo / "Rogue.kt").exists())

            # RepoLock contention refuses concurrent landing
            with sweepbridge.RepoLock("R", blocking=False):
                # Mock flock contention via patching RepoLock.__enter__ to raise BlockingIOError
                from unittest.mock import patch
                with patch.object(sweepbridge.RepoLock, "__enter__", side_effect=BlockingIOError("locked")):
                    with self.assertRaises(Refusal):
                        landing.discard_branch("R", repo)
        finally:
            runner.cleanup_worktree("R", repo)
            sweep_state.LOCKS_DIR = old_locks

    def test_needs_emu_walk_skips_pure_non_ui_diffs_and_reuses_passed_bundle(self):
        self.assertFalse(landing.needs_emu_walk([
            "app/src/main/java/com/crowleysimon/clock/service/BootReceiver.kt",
            "app/src/test/java/com/crowleysimon/clock/service/BootReceiverTest.kt",
        ]))
        self.assertTrue(landing.needs_emu_walk([
            "app/src/main/java/com/crowleysimon/clock/ui/ClockRoot.kt",
            "app/src/test/java/com/crowleysimon/clock/ui/ClockRootTest.kt",
        ]))
        self.assertTrue(landing.needs_emu_walk([
            "app/src/main/AndroidManifest.xml",
        ]))

        import appstate
        old_runs = appstate.RUNS_DIR
        appstate.RUNS_DIR = self.dir / "runs"
        try:
            bdir = appstate.RUNS_DIR / "autoland-R-reused"
            bdir.mkdir(parents=True, exist_ok=True)
            (bdir / "meta.json").write_text("{}", encoding="utf-8")
            landing.save(landing.Landing(
                id="R-prev", repo="R", base="main", from_branch=landing.WORK_BRANCH,
                pre="aaa", post="", commits=(), status="infra_failed",
                note="review timed out", gate=None, started="2026-11-28T00:00:00Z",
                finished="2026-11-28T00:05:00Z", mode="auto", tier="review",
                bundle="autoland-R-reused", work_tip="deadbeef",
            ))
            self.assertEqual(landing._reusable_emu_bundle("R", "deadbeef"), "autoland-R-reused")
            self.assertEqual(landing._reusable_emu_bundle("R", "other123"), "")
        finally:
            appstate.RUNS_DIR = old_runs

    def test_undo_landing_acquires_repo_lock_before_validating_status_or_undone_sha(self):
        import sweepbridge
        repo = a_repo(self.dir / "undo_lock")
        landed = landing.land("R", repo, green, clean_fn=lambda p, pkg="": None)
        landing.save(landing.replace(landed, undone_sha="deadbee"))
        with patch.object(sweepbridge.RepoLock, "__enter__",
                          side_effect=BlockingIOError("locked")):
            with self.assertRaises(Refusal) as ctx:
                landing.undo_landing(landed.id, repo, green)
        self.assertIn("lock", str(ctx.exception).lower())

    def test_undo_landing_rolls_back_base_when_run_gate_raises(self):
        repo = a_repo(self.dir / "undo_boom")
        landed = landing.land("R", repo, green, clean_fn=lambda p, pkg="": None)
        main_before = git(repo, "rev-parse", "main").strip()

        def boom(cmd, path):
            raise RuntimeError("gradle exploded")

        with self.assertRaises(RuntimeError):
            landing.undo_landing(landed.id, repo, boom)
        self.assertEqual(git(repo, "rev-parse", "main").strip(), main_before)
        self.assertEqual((repo / "X.kt").read_text(), "two\n")
        self.assertEqual(git(repo, "status", "--porcelain"), "")
        self.assertEqual(landing.load(landed.id).undone_sha, "")

    def test_autoland_checks_out_work_branch_before_reset_on_tampered_branch_switch(self):
        import runner
        repo = a_repo(self.dir / "branch_tamper")
        main_pre = git(repo, "rev-parse", "main").strip()
        work_pre = git(repo, "rev-parse", landing.WORK_BRANCH).strip()

        def rogue_switch_and_dirty(**kw):
            wt = Path(kw["repo_path"])
            git(wt, "checkout", "-q", "--detach", "main")
            (wt / "Rogue.kt").write_text("unverified\n")
            return self._pass_review(**kw)

        try:
            tampered = landing.autoland(
                "R", repo, green, release_pkg="com.crowleysimon.r", client=None, model=None,
                emu_runner=self._pass_emu, review_runner=rogue_switch_and_dirty,
                clean_fn=lambda p, pkg: None,
            )
            wt = runner.worktree_path("R")
            self.assertEqual(tampered.status, "failed")
            self.assertEqual(git(repo, "rev-parse", "main").strip(), main_pre,
                             "main must not be reset to work_tip on tampered branch switch")
            self.assertEqual(git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                             landing.WORK_BRANCH)
            self.assertEqual(git(repo, "rev-parse", landing.WORK_BRANCH).strip(), work_pre)
            self.assertFalse((wt / "Rogue.kt").exists())

            def rogue_switch_only(**kw):
                git(Path(kw["repo_path"]), "checkout", "-q", "--detach", "main")
                return self._pass_review(**kw)

            tampered2 = landing.autoland(
                "R", repo, green, release_pkg="com.crowleysimon.r", client=None, model=None,
                emu_runner=self._pass_emu, review_runner=rogue_switch_only,
                clean_fn=lambda p, pkg: None,
            )
            self.assertEqual(tampered2.status, "failed")
            self.assertEqual(git(repo, "rev-parse", "main").strip(), main_pre)
            self.assertEqual(git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                             landing.WORK_BRANCH)
        finally:
            runner.cleanup_worktree("R", repo)

    def test_autoland_does_not_reset_when_checkout_to_work_branch_fails(self):
        import runner
        for idx, (rc, stderr) in enumerate(((1, "ref locked"), (0, ""))):
            with self.subTest(rc=rc):
                repo = a_repo(self.dir / f"branch_co_fail_{idx}")
                main_pre = git(repo, "rev-parse", "main").strip()
                work_pre = git(repo, "rev-parse", landing.WORK_BRANCH).strip()
                self.assertNotEqual(main_pre, work_pre)
                real_run = subprocess.run
                destructive_calls = []

                def rogue_switch_and_dirty(**kw):
                    wt = Path(kw["repo_path"])
                    git(wt, "checkout", "-q", "--detach", "main")
                    (wt / "Rogue.kt").write_text("unverified\n")
                    return self._pass_review(**kw)

                def fake_run(args, **kwargs):
                    if isinstance(args, list) and "checkout" in args and "-f" in args and landing.WORK_BRANCH in args:
                        return subprocess.CompletedProcess(args, rc, stdout="", stderr=stderr)
                    if isinstance(args, list) and (
                        ("reset" in args and "--hard" in args)
                        or ("clean" in args and "-fd" in args)
                    ):
                        destructive_calls.append(args)
                    return real_run(args, **kwargs)

                try:
                    with patch.object(landing.subprocess, "run", side_effect=fake_run):
                        tampered = landing.autoland(
                            "R", repo, green, release_pkg="com.crowleysimon.r",
                            client=None, model=None,
                            emu_runner=self._pass_emu,
                            review_runner=rogue_switch_and_dirty,
                            clean_fn=lambda p, pkg: None,
                        )

                    wt = runner.worktree_path("R")
                    self.assertEqual(tampered.status, "failed")
                    self.assertEqual(tampered.tier, "review")
                    self.assertIn(landing.WORK_BRANCH, tampered.note)
                    self.assertIn("checkout", tampered.note.lower())
                    self.assertEqual(destructive_calls, [])
                    self.assertEqual(git(repo, "rev-parse", "main").strip(), main_pre,
                                     "main must not be reset to work_tip when checkout fails")
                    self.assertEqual(git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip(), "HEAD")
                    self.assertTrue((wt / "Rogue.kt").exists(),
                                    "untracked file must not be cleaned when checkout fails")
                finally:
                    runner.cleanup_worktree("R", repo)

    def test_git_subprocess_calls_pass_timeout(self):
        repo = a_repo(self.dir / "timeout_check")
        real_run = subprocess.run
        seen_timeouts = []

        def spy(args, **kwargs):
            seen_timeouts.append(kwargs.get("timeout"))
            return real_run(args, **kwargs)

        with patch.object(landing.subprocess, "run", side_effect=spy):
            landing._git(repo, "status", "--porcelain")
        self.assertEqual(seen_timeouts, [120])

    def test_autoland_verifies_in_worktree_advances_main_and_cleans_worktree(self):
        import runner
        repo = a_repo(self.dir / "wt_autoland")
        git(repo, "checkout", "-q", "main")
        wt = runner.worktree_path("R")
        seen_paths = []

        def spy_run(cmd, path):
            seen_paths.append(Path(path))
            return green(cmd, path)

        def spy_emu(**kw):
            seen_paths.append(Path(kw["repo_path"]))
            return self._pass_emu(**kw)

        def spy_review(**kw):
            seen_paths.append(Path(kw["repo_path"]))
            return self._pass_review(**kw)

        out = landing.autoland(
            "R", repo, spy_run,
            release_pkg="com.crowleysimon.r",
            client=None, model=None,
            emu_runner=spy_emu,
            review_runner=spy_review,
            clean_fn=lambda p, pkg: None,
        )
        self.assertEqual(out.status, "passed", out.note)
        self.assertTrue(seen_paths)
        self.assertTrue(all(p == wt for p in seen_paths), seen_paths)
        self.assertFalse(wt.exists(), "worktree must be removed after autoland passes")
        self.assertEqual(git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip(), "main")
        self.assertEqual(git(repo, "branch", "--list", landing.WORK_BRANCH), "")
        self.assertEqual((repo / "X.kt").read_text(), "two\n")

    def test_land_runs_gate_in_worktree_and_cleans_up_after_merge(self):
        import runner
        repo = a_repo(self.dir / "wt_land")
        git(repo, "checkout", "-q", "main")
        wt = runner.worktree_path("R")
        seen_cwds = []

        def spy_run(cmd, path):
            seen_cwds.append(Path(path))
            return green(cmd, path)

        out = landing.land("R", repo, spy_run, clean_fn=lambda p, pkg="": None)
        self.assertEqual(out.status, "passed", out.note)
        self.assertTrue(seen_cwds)
        self.assertTrue(all(p == wt for p in seen_cwds), seen_cwds)
        self.assertFalse(wt.exists())
        self.assertEqual(git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip(), "main")
        self.assertEqual(git(repo, "branch", "--list", landing.WORK_BRANCH), "")
        self.assertEqual((repo / "X.kt").read_text(), "two\n")

    def test_discard_branch_and_revert_commit_handle_managed_worktree(self):
        import runner
        repo = a_repo(self.dir / "wt_discard")
        git(repo, "checkout", "-q", "main")
        wt = runner.ensure_worktree("R", repo)
        sha = landing.pending_commits(repo)[0]["sha"]
        r = landing.revert_commit("R", repo, sha)
        self.assertEqual(r.status, "reverted", r.note)
        self.assertEqual(git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip(), "main")
        self.assertEqual((wt / "X.kt").read_text(), "one\n")

        rec, _shas = landing.discard_branch("R", repo, clean_fn=lambda p, pkg="": None)
        self.assertEqual(rec.status, "discarded")
        self.assertFalse(wt.exists())
        self.assertEqual(git(repo, "branch", "--list", landing.WORK_BRANCH), "")
        self.assertEqual(git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip(), "main")
