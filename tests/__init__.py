"""Put both the package root and this directory on sys.path.

Tests then `import appstate`, `import bundle` and `import harness` uniformly,
however the suite is invoked -- `python3 -m unittest tests.test_state` from
foreman/ or `python3 -m unittest discover -s tests -t .`. This is the same
device sweep's modules use.
"""
import pathlib
import sys

_HERE = pathlib.Path(__file__).resolve().parent
for _p in (str(_HERE.parent), str(_HERE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# Mutable runtime state must never leak into the live checkout during tests:
# point every module's state directory/file at a throwaway root by default.
import atexit  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402
import tempfile  # noqa: E402

import appstate  # noqa: E402

_TEST_STATE_ROOT = pathlib.Path(tempfile.mkdtemp(prefix="foreman-state-tests-"))
os.environ["FOREMAN_DATA_DIR"] = str(_TEST_STATE_ROOT)
appstate.set_data_dir(_TEST_STATE_ROOT)
atexit.register(shutil.rmtree, _TEST_STATE_ROOT, True)

import auto_answer  # noqa: E402
import autoland_review  # noqa: E402
import autopilot  # noqa: E402
import batch  # noqa: E402
import benchmark  # noqa: E402
import budget  # noqa: E402
import critique  # noqa: E402
import critique_review  # noqa: E402
import factory  # noqa: E402
import feature_map  # noqa: E402
import fieldnotes  # noqa: E402
import install  # noqa: E402
import landing  # noqa: E402
import model_pool  # noqa: E402
import patterns  # noqa: E402
import plans  # noqa: E402
import probe  # noqa: E402
import proposals  # noqa: E402
import quota  # noqa: E402
import registry  # noqa: E402
import repair  # noqa: E402
import summaries  # noqa: E402
import sweepbridge  # noqa: E402
import usage  # noqa: E402

appstate.RUNS_DIR = _TEST_STATE_ROOT / "runs"
appstate.DECISIONS_DIR = _TEST_STATE_ROOT / "decisions"
auto_answer.AUTO_ANSWERS_DIR = _TEST_STATE_ROOT / "auto_answers"
autoland_review.REVIEWS_DIR = _TEST_STATE_ROOT / "reviews"
autopilot.AUTOPILOT_STATE_PATH = _TEST_STATE_ROOT / "autopilot_state.json"
batch.BATCH_DIR = _TEST_STATE_ROOT / "batches"
benchmark.BENCH_DIR = _TEST_STATE_ROOT / "benchmarks"
budget.BUDGET_DIR = _TEST_STATE_ROOT / "digests"
budget.RUNS_DIR = _TEST_STATE_ROOT / "budget_runs"
critique.CRITIQUE_DIR = _TEST_STATE_ROOT / "critiques"
critique_review.CRITIQUE_REVIEWS_DIR = _TEST_STATE_ROOT / "critique_reviews"
factory.FACTORY_DIR = _TEST_STATE_ROOT / "factory_runs"
feature_map.FEATURE_MAPS_DIR = _TEST_STATE_ROOT / "feature_maps"
fieldnotes.FIELD_NOTES_DIR = _TEST_STATE_ROOT / "field_notes"
install.INSTALLS_DIR = _TEST_STATE_ROOT / "installs"
landing.LANDINGS_DIR = _TEST_STATE_ROOT / "landings"
landing.REVERTS_DIR = _TEST_STATE_ROOT / "reverts"
model_pool.STATE_PATH = _TEST_STATE_ROOT / "model_pool_state.json"
patterns.PATTERNS_DIR = _TEST_STATE_ROOT / "patterns"
plans.STATE_DIR = _TEST_STATE_ROOT / "plans_state"
probe.PROBES_DIR = _TEST_STATE_ROOT / "probes"
proposals.PROPOSALS_DIR = _TEST_STATE_ROOT / "proposals"
quota.STATE_PATH = _TEST_STATE_ROOT / "quota_state.json"
registry.CONFIG_PATH = _TEST_STATE_ROOT / "foreman.json"
repair.REPAIR_DIR = _TEST_STATE_ROOT / "repairs"
summaries.SUMMARIES_DIR = _TEST_STATE_ROOT / "summaries"
summaries.ANNOTATIONS_PATH = _TEST_STATE_ROOT / "annotations.json"
usage.USAGE_DIR = _TEST_STATE_ROOT / "usage"
if not sweepbridge.HAS_SWEEP:
    import state as _sweep_state  # noqa: E402
    _sweep_root = _TEST_STATE_ROOT / ".sweep_state"
    _sweep_state._STATE_ROOT = _sweep_root
    _sweep_state.QUEUE_DIR = _sweep_root / "queues"
    _sweep_state.FINDINGS_PATH = _sweep_root / "findings.json"
    _sweep_state.LOCKS_DIR = _sweep_root / "locks"
