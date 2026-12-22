# Architecture Hardening P1 — Data Root, Worktree Isolation, Cross-Process Locks & Trust Boundaries Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Isolate mutable runtime state under `FOREMAN_DATA_DIR`, execute coding/proving/autoland work on managed git worktrees with verify-before-commit, enforce cross-process emulator locking and per-repo concurrency, narrow read-only AI session permissions, enforce `budget.py` caps, and complete startup reconcilers.

**Architecture:** Six self-contained tasks building sequentially on P0: (1) `appstate.data_dir()` + fsync + file locks + `tests/__init__.py` simplification; (2) managed per-repo `git worktree` lifecycle for `dispatch`/`runner`/`repair`/`landing` + `factory.plan_feature` locking; (3) cross-process `EMU_LOCK` lease + per-repo concurrent prover pool; (4) narrowed read-only OpenCode permissions; (5) `budget.py` real cost/minute cap enforcement + `budget`/`factory` startup reconcilers + `gate.py` zero-test/stale-XML hardening; (6) `AutoAnswer` telemetry attribution + `session_runner` `ServiceUnavailable` deadline fix.

**Tech Stack:** Python 3.12+ standard library (`fcntl`, `concurrent.futures`, `os.fsync`), `git worktree`, `pytest`.

**Spec:** `docs/superpowers/specs/2026-12-22-arch-hardening-design.md`

## Global Constraints

- Python 3.12+ standard library only at runtime.
- `appstate.data_dir()` resolution order: `FOREMAN_DATA_DIR` env var -> `FOREMAN_ROOT` when `(FOREMAN_ROOT / "foreman.json").exists() or (FOREMAN_ROOT / "runs").is_dir()` -> `$XDG_DATA_HOME/foreman` (default `~/.local/share/foreman`).
- Code/asset paths (`static/`, `config/`, `vendor/`) always resolve under `appstate.FOREMAN_ROOT`.
- Existing test suites that rebind module-level `*_DIR` / `*_PATH` attributes must continue to work cleanly.
- Worktree execution must never leave orphaned worktrees behind on normal completion or crash recovery.

## Review Focus

- An active workspace with `foreman.json` or `runs/` in repo root keeps using repo root automatically when `FOREMAN_DATA_DIR` is unset.
- A fresh checkout with no legacy files writes zero runtime artifacts into the git checkout directory.
- Concurrent `foreman adaptive-probe` CLI and `foreman serve` Tier-3 `emu_gate` cannot drive `emulator-5554` at the same time.
- A `budget.start_run()` hitting `cost_cap_usd` or `device_minutes_cap` (or `abort_run()`) stops approving proposals immediately.
- `gate.run_gate()` rejects `exit_code == 0` when `test_count == 0` or only stale `TEST-*.xml` files exist.

---

### Task 1: Introduce `appstate.data_dir()`, `os.fsync`, file-locked config/decisions, and unify store paths

**Files:**
- Modify: `appstate.py`, `registry.py`, `decisions.py`, `summaries.py`, `autopilot.py`, `batch.py`, `benchmark.py`, `budget.py`, `critique.py`, `critique_review.py`, `factory.py`, `feature_map.py`, `fieldnotes.py`, `install.py`, `landing.py`, `model_pool.py`, `patterns.py`, `plans.py`, `probe.py`, `proposals.py`, `quota.py`, `repair.py`, `usage.py`, `pruning.py`, `_sweep_fallback/state.py`, `tests/__init__.py`
- Test: `tests/test_state.py`, `tests/test_decisions.py`, `tests/test_registry.py`

**Interfaces:**
- `appstate.data_dir() -> Path`: resolves `FOREMAN_DATA_DIR` -> legacy `FOREMAN_ROOT` fallback -> `$XDG_DATA_HOME/foreman` (`~/.local/share/foreman`).
- `appstate.set_data_dir(path: Path | None) -> Path`: updates `DATA_DIR`, `RUNS_DIR`, `DECISIONS_DIR`, and provides `appstate.data_path(*parts)` helper; module globals continue to default via `appstate.data_path(...)` (or dynamic lookup when `None`).
- `appstate.write_json(path: Path, obj: object) -> None`: flush + `os.fsync(fh.fileno())` before `os.replace`.
- `appstate.file_lock(name: str)` context manager using `fcntl.flock` under `data_dir() / ".locks"`: used by `registry.save_*`, `autopilot.save_config`, `budget.save_config` (fixing `budget._config_path()` to use `registry.CONFIG_PATH`), and `DecisionStore.put()`.
- `_sweep_fallback/state.py`: root `.sweep_state` under `appstate.data_dir() / ".sweep_state"`.
- `tests/__init__.py`: set `FOREMAN_DATA_DIR` / `appstate.set_data_dir(_TEST_STATE_ROOT)` + `atexit` cleanup, plus redirect `benchmark.BENCH_DIR` and `_sweep_fallback` paths cleanly.

- [ ] **Step 1: Write failing tests in `tests/test_state.py`, `tests/test_decisions.py`, `tests/test_registry.py`**
  - Test `FOREMAN_DATA_DIR` override, XDG default on clean root, and automatic fallback to `FOREMAN_ROOT` when legacy `foreman.json` or `runs/` exists.
  - Test concurrent `registry.save_model` + `autopilot.save_config` do not clobber keys in `foreman.json`.
  - Test concurrent `DecisionStore.put` calls preserve all decisions.
- [ ] **Step 2: Run tests to verify RED**
- [ ] **Step 3: Implement `data_dir()`, `fsync`, `file_lock`, wire modules & `tests/__init__.py`**
- [ ] **Step 4: Run `pytest -q tests/test_state.py tests/test_decisions.py tests/test_registry.py tests/test_sweepbridge.py`**
- [ ] **Step 5: Commit**
  `git add appstate.py registry.py decisions.py summaries.py autopilot.py batch.py benchmark.py budget.py critique.py critique_review.py factory.py feature_map.py fieldnotes.py install.py landing.py model_pool.py patterns.py plans.py probe.py proposals.py quota.py repair.py usage.py pruning.py _sweep_fallback/state.py tests/__init__.py tests/test_state.py tests/test_decisions.py tests/test_registry.py && git commit -m "feat(state): separate FOREMAN_DATA_DIR from code root, add fsync and file locks"`

---

### Task 2: Isolated `git worktree` execution for dispatch/repair/autoland & safe `factory.plan_feature()`

**Files:**
- Modify: `runner.py`, `dispatch.py`, `repair.py`, `landing.py`, `factory.py`, `orchestrator.py`
- Test: `tests/test_runner.py`, `tests/test_dispatch.py`, `tests/test_landing.py`, `tests/test_factory.py`

**Interfaces:**
- `runner.ensure_worktree(repo: str, repo_path: Path, base_branch: str = "") -> Path`: creates/reuses a managed worktree under `appstate.data_dir() / "worktrees" / repo` checked out on `foreman/work` (from `base_branch` or `HEAD`), keeping the user's primary checkout untouched.
- `runner.cleanup_worktree(repo: str, repo_path: Path) -> None`: removes worktree cleanly on `landing.land` / `autoland` / `discard_branch` and prunes stale worktree refs during `orchestrator` startup reconciliation.
- `dispatch`, `repair`, and `landing` run coding sessions, proving, repair sessions, and Tier 2/3/4 verification inside the worktree path, while `land` / `autoland` fast-forward/merge `foreman/work` into `base` in `repo_path` and clean up the worktree.
- `factory.plan_feature`: acquire `RepoLock(repo)` and refuse dirty primary trees cleanly (or write via worktree/branch) instead of leaving untracked files in a clean checkout.

- [ ] **Step 1: Write failing tests in `tests/test_runner.py`, `tests/test_landing.py`, `tests/test_factory.py`**
  - Verify primary checkout stays on `main` and clean while `dispatch`/`prove_task`/`autoland` build and verify in the worktree, and `main` advances cleanly on `autoland`.
  - Verify `factory.plan_feature` acquires `RepoLock` and fails cleanly on dirty repo rather than corrupting git state.
- [ ] **Step 2: Run targeted tests to verify RED**
- [ ] **Step 3: Implement worktree management and wire `dispatch`, `repair`, `landing`, `factory`**
- [ ] **Step 4: Run `pytest -q tests/test_runner.py tests/test_dispatch.py tests/test_landing.py tests/test_repair.py tests/test_factory.py`**
- [ ] **Step 5: Commit**
  `git add runner.py dispatch.py repair.py landing.py factory.py orchestrator.py tests/test_runner.py tests/test_dispatch.py tests/test_landing.py tests/test_factory.py && git commit -m "feat(git): isolate coding, proving, repair, and autoland into managed git worktrees"`

---

### Task 3: Cross-process emulator lease & concurrent per-repo prover worker pool

**Files:**
- Modify: `emu_gate.py`, `orchestrator.py`, `routes_proposals.py`, `probe.py`, `adaptive_probe.py`, `fuzz.py`, `roam.py`, `landing.py`
- Test: `tests/test_emu_gate.py`, `tests/test_orchestrator.py`, `tests/test_adaptive_probe.py`

**Interfaces:**
- `emu_gate.acquire_emulator_lease(serial: str, owner: str, *, blocking: bool = False) -> contextlib.AbstractContextManager`: wraps process-local lock + `fcntl.flock` on `appstate.data_dir() / "locks" / f"emu-{safe_serial}.lock"` + JSON lease metadata (`owner`, `pid`, `started_at`).
- Async probes (`routes_proposals.py`, `orchestrator._run_hunt`) keep an active lease metadata check (`emu_gate.emulator_busy(serial)`) enforced while `probe.active_for` holds `emulator-5554`, preventing `emu_gate.run_emu_gate` or `landing.default_clean` from hijacking the emulator mid-probe.
- `adaptive_probe.run_app_probe`, `fuzz`, and `roam` acquire `acquire_emulator_lease(serial, ...)` when targeting `emulator-5554`.
- `orchestrator._prove_loop`: replace single sequential thread with a bounded `ThreadPoolExecutor` (`max_workers=max(2, reg.max_concurrent)`) using per-repo locks (`_repo_worker_lock(repo)`) so distinct repos prove/land in parallel while same-repo jobs stay strictly serialized.

- [ ] **Step 1: Write failing tests in `tests/test_emu_gate.py` and `tests/test_orchestrator.py`**
  - Cross-process/lease contention refuses `run_emu_gate` with `infra_failed` when an async probe owns `emulator-5554`.
  - Two queued proof/autoland jobs for *different* repos execute concurrently in `_prove_loop` while same-repo jobs serialize.
- [ ] **Step 2: Run targeted tests to verify RED**
- [ ] **Step 3: Implement cross-process lease & concurrent prover pool**
- [ ] **Step 4: Run `pytest -q tests/test_emu_gate.py tests/test_orchestrator.py tests/test_adaptive_probe.py`**
- [ ] **Step 5: Commit**
  `git add emu_gate.py orchestrator.py routes_proposals.py probe.py adaptive_probe.py fuzz.py roam.py landing.py tests/test_emu_gate.py tests/test_orchestrator.py tests/test_adaptive_probe.py && git commit -m "feat(concurrency): add cross-process emulator lease and parallel per-repo prover pool"`

---

### Task 4: Narrow OpenCode session permissions for read-only & probe stages

**Files:**
- Modify: `appstate.py`, `critique.py`, `probe.py`, `critique_review.py`, `autoland_review.py`, `auto_answer.py`, `emu_gate.py`, `factory.py`, `dispatch.py`, `repair.py`
- Test: `tests/test_critique.py`, `tests/test_autoland_review.py`, `tests/test_auto_answer.py`, `tests/test_emu_gate.py`

**Interfaces:**
- `appstate.read_only_permissions(repo_path: Path) -> list[dict]`: grants `read` / `glob` / `grep` / scoped `external_directory` for `repo_path` and `guidelines_path().parent`, **without** unrestricted `shell: *` or `~/Development/*` write permissions.
- `appstate.probe_permissions(repo_path: Path, walk_dir: Path) -> list[dict]`: grants read-only repo inspection plus scoped `shell` for `python3 walkctl.py ...` (or narrow command permissions), instead of unrestricted `~/Development/*`.
- Update `critique`, `critique_review`, `autoland_review`, `auto_answer`, `probe`, `emu_gate`, `factory` to use the narrowed permission sets, and keep `dispatch`/`repair` using a shared `appstate.coding_permissions(worktree_path)` helper.

- [ ] **Step 1: Write failing tests verifying read-only stages do not request wildcard `shell: *` or `~/Development/*` permissions**
- [ ] **Step 2: Run targeted tests to verify RED**
- [ ] **Step 3: Implement permission helpers and wire callers**
- [ ] **Step 4: Run `pytest -q tests/test_critique.py tests/test_critique_review.py tests/test_autoland_review.py tests/test_auto_answer.py tests/test_emu_gate.py tests/test_probe.py`**
- [ ] **Step 5: Commit**
  `git add appstate.py critique.py probe.py critique_review.py autoland_review.py auto_answer.py emu_gate.py factory.py dispatch.py repair.py tests/test_critique.py tests/test_autoland_review.py tests/test_auto_answer.py tests/test_emu_gate.py && git commit -m "security: scope OpenCode permissions for read-only, probe, and coding stages"`

---

### Task 5: Enforce `budget.py` caps, add `budget`/`factory` startup reconcilers, and harden `gate.py`

**Files:**
- Modify: `budget.py`, `factory.py`, `orchestrator.py`, `server.py`, `gate.py`, `runner.py`
- Test: `tests/test_budget.py`, `tests/test_factory.py`, `tests/test_gate.py`, `tests/test_orchestrator.py`

**Interfaces:**
- `budget.start_run`: track elapsed `device_minutes` and `usage.report(...)` / incremental run cost against `cfg.cost_cap_usd` and `cfg.device_minutes_cap`, check `aborted` flag under `_RUN_LOCK` each iteration, and stop approving proposals once any cap is reached or aborted. Use microsecond run IDs (`%Y%m%dT%H%M%S%fZ`) and atomic `appstate.write_text` or `write_json`/temp+replace for digest files.
- `budget.reconcile_interrupted() -> int` & `factory.reconcile_interrupted() -> int`: mark stranded `"running"` records as `"failed"` (`"interrupted by server restart"`) and invoke both in `orchestrator.startup_reconcile_all()` (and call `startup_reconcile_all()` from `server.serve()`).
- `runner.run_gradle`: delete stale `TEST-*.xml` files under `app/build/test-results/testDebugUnitTest` before invoking Gradle; `gate.run_gate`: fail closed when `test_step.test_count is None or test_step.test_count <= 0`.

- [ ] **Step 1: Write failing tests in `tests/test_budget.py`, `tests/test_factory.py`, `tests/test_gate.py`**
  - Test `budget.start_run` stops when `cost_cap_usd` or `device_minutes_cap` is exceeded, and honors `abort_run()` mid-loop.
  - Test `budget.reconcile_interrupted()` and `factory.reconcile_interrupted()` transition `"running"` records on startup.
  - Test `gate.run_gate` fails when `test_count == 0` and `run_gradle` clears stale XML reports.
- [ ] **Step 2: Run targeted tests to verify RED**
- [ ] **Step 3: Implement changes**
- [ ] **Step 4: Run `pytest -q tests/test_budget.py tests/test_factory.py tests/test_gate.py tests/test_orchestrator.py`**
- [ ] **Step 5: Commit**
  `git add budget.py factory.py orchestrator.py server.py gate.py runner.py tests/test_budget.py tests/test_factory.py tests/test_gate.py tests/test_orchestrator.py && git commit -m "fix(budget,gate,factory): enforce budget cost/time caps, add startup reconcilers, and reject 0-test/stale-XML gates"`

---

### Task 6: Fix `auto_answer.py` telemetry attribution & `session_runner.py` outage deadline bug

**Files:**
- Modify: `auto_answer.py`, `session_runner.py`
- Test: `tests/test_auto_answer.py`, `tests/test_session_runner.py`

**Interfaces:**
- `auto_answer`: pass `repo=repo` to `usage.record_from_client(...)` so auto-answer spend attributes to the right app.
- `session_runner.run_blocking_session`: compute remaining grace / shift `deadline += paused_for` *during* the `ServiceUnavailable` wait loop (or pause countdown while `down_since is not None` until `unavailable_grace_s` elapses) so an outage shorter than `unavailable_grace_s` never triggers a premature timeout.

- [ ] **Step 1: Write failing tests in `tests/test_auto_answer.py` and `tests/test_session_runner.py`**
- [ ] **Step 2: Run targeted tests to verify RED**
- [ ] **Step 3: Implement fixes**
- [ ] **Step 4: Run `pytest -q tests/test_auto_answer.py tests/test_session_runner.py` and full `pytest -q`**
- [ ] **Step 5: Commit**
  `git add auto_answer.py session_runner.py tests/test_auto_answer.py tests/test_session_runner.py && git commit -m "fix(auto_answer,session_runner): attribute auto-answer usage to repo and pause deadline during unavailable grace"`
