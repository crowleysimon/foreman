"""The seam to sweep. Everything else in foreman depends on these bindings."""
import sys
import unittest
from pathlib import Path

import sweepbridge


_FOREMAN_DIR = Path(__file__).resolve().parent.parent
_SWEEP_DIR = sweepbridge.SWEEP_DIR
_HAS_SWEEP = sweepbridge.HAS_SWEEP

# Directories inside foreman/ that are not importable top-level modules.
_SKIP = {"tests", "static", "tools", "__pycache__", ".git", ".superpowers",
         "decisions", "runs"}


def _top_level_stems(directory: Path) -> set[str]:
    """Stems of *.py files in *directory* (non-recursive, skip sub-packages)."""
    return {
        p.stem
        for p in directory.iterdir()
        if p.suffix == ".py" and p.stem != "__init__"
    }


class SeamTest(unittest.TestCase):
    @unittest.skipUnless(_HAS_SWEEP, "sibling ../sweep checkout not present")
    def test_sweep_is_found_and_named(self):
        self.assertTrue(sweepbridge.SWEEP_DIR.is_dir())
        self.assertEqual(sweepbridge.SWEEP_DIR.name, "sweep")

    def test_the_models_are_sweeps_own(self):
        # The classes must be identity-equal to sweep's, not lookalikes:
        # foreman writes sweep's files and a duplicate would drift.
        import findings as sweep_findings
        import workqueue as sweep_workqueue
        self.assertIs(sweepbridge.Finding, sweep_findings.Finding)
        self.assertIs(sweepbridge.Evidence, sweep_findings.Evidence)
        self.assertIs(sweepbridge.Task, sweep_workqueue.Task)

    def test_foremans_own_state_is_not_shadowed(self):
        # import appstate must resolve to foreman's module, not a lookalike.
        # Checking the directory name made this fail in any worktree whose
        # path does not contain "foreman"; the real invariant is that the
        # module's root is its own directory and contains foreman's CLI.
        from pathlib import Path
        import appstate
        self.assertEqual(appstate.FOREMAN_ROOT,
                         Path(appstate.__file__).resolve().parent)
        self.assertTrue((appstate.FOREMAN_ROOT / "foreman.py").is_file())
        self.assertNotIn("sweep", str(appstate.FOREMAN_ROOT))

    def test_repo_lock_is_sweeps(self):
        import state as sweep_state
        self.assertIs(sweepbridge.RepoLock, sweep_state.RepoLock)

    def test_route_to_composable_is_sweeps_own(self):
        # The gap report's declared routes come from sweep's nav reader. A
        # lookalike would silently produce a different route list and the gap
        # report would be measuring nothing.
        import manifest as sweep_manifest
        self.assertIs(sweepbridge.route_to_composable,
                      sweep_manifest.route_to_composable)

    def test_the_queue_api_is_present(self):
        for name in ("build_queue", "merge_queue", "load_queue", "save_queue",
                     "next_task", "advance"):
            self.assertTrue(callable(getattr(sweepbridge, name)), name)


class ModuleCollisionTest(unittest.TestCase):
    """No foreman top-level module name may collide with sweep or stdlib.

    foreman/state.py and sweep/state.py shared a name; the moment sweep's
    directory joined sys.path one silently resolved to the other.  The rename
    to appstate fixed that collision; this test prevents the next one from
    being introduced -- by any future module, regardless of sys.path ordering.
    """

    def test_no_module_name_collisions(self):
        foreman_stems = _top_level_stems(_FOREMAN_DIR) - _SKIP

        # Collisions with stdlib (always checked, with or without sibling sweep)
        stdlib = set(sys.stdlib_module_names)
        stdlib_overlap = foreman_stems & stdlib
        self.assertEqual(
            stdlib_overlap, set(),
            f"foreman modules shadow stdlib names: {sorted(stdlib_overlap)}; "
            "rename to avoid masking standard library modules"
        )

        if not _HAS_SWEEP:
            self.skipTest("sibling ../sweep checkout not present")

        sweep_stems = _top_level_stems(_SWEEP_DIR)

        # Collisions with sweep
        overlap = foreman_stems & sweep_stems
        self.assertEqual(
            overlap, set(),
            f"foreman and sweep share module names: {sorted(overlap)}; "
            "rename the foreman module to avoid silent resolution conflicts"
        )
