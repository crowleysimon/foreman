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

# Telemetry is observational and must not litter the checkout: point every
# test run's usage records at a throwaway directory of its own.
import tempfile  # noqa: E402

import autopilot  # noqa: E402
import model_pool  # noqa: E402
import quota  # noqa: E402
import usage  # noqa: E402

_TEST_STATE_ROOT = pathlib.Path(tempfile.mkdtemp(prefix="foreman-state-tests-"))
usage.USAGE_DIR = _TEST_STATE_ROOT / "usage"
quota.STATE_PATH = _TEST_STATE_ROOT / "quota_state.json"
model_pool.STATE_PATH = _TEST_STATE_ROOT / "model_pool_state.json"
autopilot.AUTOPILOT_STATE_PATH = _TEST_STATE_ROOT / "autopilot_state.json"
