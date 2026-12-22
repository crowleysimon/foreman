# Architecture Hardening P2 — Decoupling, Consolidation, UI & Test/CI Hygiene Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminate `server.py <-> orchestrator.py` global/host-binding coupling, consolidate duplicated failover/store/device/benchmark code, simplify the frontend UI & polling, refactor `tests/test_server.py`, and modernize CI/packaging.

**Architecture:** Seven focused tasks: (1) shared utilities (`timefmt`, JSON store base, `pricing.py` rolling holiday/cache lock, `summaries.py` tolerant loader, `metrics.py` non-mutating paths); (2) `AppContext` + `server.py`/`orchestrator.py`/`routes_*.py` decoupling + indexed batch/run caches; (3) unified `model_pool.run_with_free_failover()` + stat decay + tightened error classification; (4) device/emulator & bundle consolidation (`walkctl`, `adaptive_probe`, `fuzz`, `roam`/`explore` via `device.py` + `bundle.py`); (5) `benchmark.py` public-API refactor + Tier 2a linting parity; (6) frontend `LiveSessionWidget` extraction, legacy DOM removal & single poll consolidation; (7) `tests/test_server.py` split + Node JS behavior tests + `mkdtemp` cleanup + `pyproject.toml` & CI updates.

**Tech Stack:** Python 3.12+ standard library, vanilla JS + Node test runner (`node --test`), `pytest`.

**Spec:** `docs/superpowers/specs/2026-12-22-arch-hardening-design.md`

## Global Constraints

- Python 3.12+ standard library only at runtime; `node` used only for dev/CI syntax & JS behavior tests.
- All HTTP API routes, payloads, and CLI subcommands maintain external contract compatibility.
- Existing `foreman` state JSON files load cleanly after store refactors.
- Zero leaked temporary directories during `pytest -q`.

## Review Focus

- Removing `orchestrator.bind_host` and private re-exports must not break any route handler or test monkeypatch path.
- `benchmark.py` must include Tier 2a (`slop_lint` + `kotlin_ast_lint`) without requiring live Detekt when optional.
- `walkctl capture --dark` interrupted mid-capture or error must never leave the emulator stuck in night mode.
- Frontend refactoring must keep keyboard shortcuts (`j`/`k`, `a`/`d`, `Enter`, `b`), focus-preserving live panes, and Classifier/Reviewer/Executor dropdowns functional.
- All ~247 removed static JS string-pinning tests are replaced by meaningful API + Node-executed JS unit tests covering the actual logic.

---

### Task 1: Shared timestamp/JSON-store primitives & `pricing.py`/`summaries.py`/`metrics.py` cleanup

**Files:**
- Create: `store.py` (shared ISO timestamps, numeric coercion, JSON record directory store helpers)
- Modify: `pricing.py`, `summaries.py`, `metrics.py`, `landing.py`, `repair.py`, `fieldnotes.py`, `critique.py`, `critique_review.py`, `auto_answer.py`, `factory.py`, `patterns.py`, `quota.py`, `usage.py`
- Test: `tests/test_pricing.py`, `tests/test_summaries.py`, `tests/test_state.py`

**Interfaces:**
- `store.utc_stamp() -> str`, `store.parse_iso(text: str) -> datetime | None`, `store.JsonDirStore(dir_fn, cls, ...)`.
- `pricing.py`: guard `_CACHE` with `_CACHE_LOCK`; replace hardcoded 2026-only `HOLIDAY_RANGES` with structured/extensible holiday lookup + explicit off-peak fallback warning/flag.
- `summaries.py`: filter unknown keys against `dataclasses.fields(Summary)` in `load()` so schema additions never break older records.
- `metrics.py`: pass explicit `landings_dir`/`reverts_dir` arguments to `landing.list_landings`/`list_reverts` instead of mutating `landing.LANDINGS_DIR` globals; separate pre-land discards from post-land undos.

- [ ] **Step 1: Write failing tests for `store.py`, `summaries.load()` unknown keys, `pricing._CACHE` thread safety, and `metrics.compute()` non-mutation**
- [ ] **Step 2: Run targeted tests to verify RED**
- [ ] **Step 3: Implement `store.py` and adopt across modules**
- [ ] **Step 4: Run `pytest -q tests/test_pricing.py tests/test_summaries.py tests/test_state.py tests/test_fieldnotes_and_review.py`**
- [ ] **Step 5: Commit**
  `git add store.py pricing.py summaries.py metrics.py landing.py repair.py fieldnotes.py critique.py critique_review.py auto_answer.py factory.py patterns.py quota.py usage.py tests/test_pricing.py tests/test_summaries.py tests/test_state.py && git commit -m "refactor(stores): extract shared store/timestamp helpers, harden Summary loading and metrics isolation"`

---

### Task 2: Decouple `server.py` <-> `orchestrator.py` via `AppContext` & add indexed read caches

**Files:**
- Create: `appcontext.py`
- Modify: `server.py`, `orchestrator.py`, `routes_autopilot.py`, `routes_proposals.py`, `routes_landings.py`, `routes_runs.py`
- Test: `tests/test_server.py`, `tests/test_orchestrator.py`

**Interfaces:**
- `appcontext.AppContext`: holds `registry_fn`, `client_fn`, `safe_client_fn`, `prove_run_fn`, `latest_bundle_fn`, `now_fn`, shared locks, claim sets, and indexed caches (`BatchIndex`, `BundleIndex`).
- `orchestrator.Orchestrator(ctx: AppContext)` (keeping module-level compatibility functions delegating to a default `AppContext` where CLI/tests call them directly, removing `bind_host()`, `_h(...)`, and the ~55 private re-exports on `server.py`).
- Declarative route dispatch tables in `routes_*.py` splitting `routes_landings.handle_post` (603 LOC), `routes_proposals.handle_post` (317 LOC), and `routes_autopilot.handle_post` (243 LOC) into small per-endpoint functions.
- Indexed caches: `BatchIndex` and `BundleIndex` eliminate `O(R*B)` / `O(T*B)` batch rescans on `/api/queue` and `/api/pending` and eliminate full `RunBundle` parses in `_previous_bundle`. Synchronize `_BUNDLES_CACHE`, `_DEVICE_CACHE`, `_PENDING_CACHE`, and `_BAD_*_WARNED` under locks.

- [ ] **Step 1: Write failing tests for `AppContext` wiring, `_previous_bundle` metadata-only scan, and concurrent cache access**
- [ ] **Step 2: Run targeted tests to verify RED**
- [ ] **Step 3: Implement `AppContext`, refactor `orchestrator.py` / `server.py` / `routes_*.py`**
- [ ] **Step 4: Run `pytest -q tests/test_server.py tests/test_orchestrator.py`**
- [ ] **Step 5: Commit**
  `git add appcontext.py server.py orchestrator.py routes_autopilot.py routes_proposals.py routes_landings.py routes_runs.py tests/test_server.py tests/test_orchestrator.py && git commit -m "refactor(server): decouple server and orchestrator via AppContext and indexed caches"`

---

### Task 3: Unify free-model failover & refine `model_pool.py` scoring/classification

**Files:**
- Modify: `model_pool.py`, `dispatch.py`, `critique.py`, `auto_answer.py`, `orchestrator.py`
- Test: `tests/test_model_pool.py`, `tests/test_failover.py`, `tests/test_critique.py`

**Interfaces:**
- `model_pool.run_with_free_failover(...)`: single helper handling error classification, `record_failure`, `tried_free` tracking, `MAX_FREE_FAILOVERS` enforcement, and paid fallback.
- `model_pool.py`: tighten `_UNAVAILABLE_RE` / `_RATE_LIMIT_RE` so incidental Gradle/app error strings do not cause 6h cooldowns; apply exponential/window decay to outcome `stats` so chronic models can recover after cooldown/time.
- Deduplicate `critique.start` / `critique.restart_queued` and `autopilot.gate_status` / `shift_mode` / `pick_*bug_task`.

- [ ] **Step 1: Write failing tests for unified failover, incidental-error non-cooldown, and outcome stat decay**
- [ ] **Step 2: Run targeted tests to verify RED**
- [ ] **Step 3: Implement changes across `model_pool.py`, `dispatch.py`, `critique.py`, `auto_answer.py`, `orchestrator.py`, `autopilot.py`**
- [ ] **Step 4: Run `pytest -q tests/test_model_pool.py tests/test_failover.py tests/test_critique.py tests/test_autopilot.py`**
- [ ] **Step 5: Commit**
  `git add model_pool.py dispatch.py critique.py auto_answer.py orchestrator.py autopilot.py tests/test_model_pool.py tests/test_failover.py tests/test_critique.py tests/test_autopilot.py && git commit -m "refactor(model_pool): unify free-model failover loop, tighten error regexes, and decay outcome stats"`

---

### Task 4: Consolidate device/emulator ADB gateway, XML parser, keycodes & bundle writing

**Files:**
- Modify: `device.py`, `emulator.py`, `capture.py`, `walkctl.py`, `adaptive_probe.py`, `fuzz.py`, `roam.py`, `explore.py`, `checker.py`
- Test: `tests/test_device.py`, `tests/test_walkctl.py`, `tests/test_adaptive_probe.py`, `tests/test_roam.py`, `tests/test_checker.py`

**Interfaces:**
- `device.py`: add `KEYCODES` / `KEY_ALIASES` (single canonical table), `EMU_W, EMU_H = 640, 960`, `Device.screencap()`, `Device.uiautomator_text()` (removing stale `/sdcard/ui.xml` before dump + preferring `/dev/tty`), `Device.launch()` (with `-W` + bounded foreground settle retry), and `Device.parse_ui_nodes(xml_text)` shared XML parser.
- `walkctl.py`: route ADB calls through `device.Device`, finalize bundles via `bundle.write_bundle` (recording tracked/step routes instead of hardcoding `"Probe"`), and ensure dark mode resets cleanly on startup/cleanup.
- `adaptive_probe.py`: drop private `walkctl._*` calls; use `Device` + `walkctl` public helpers and `registry.debug_package()`.
- `fuzz.py` & `roam.py`/`explore.py`: reuse `device.component_name()`, `device.KEYCODES`, and shared XML parser (keeping `roam`/`explore` CLI-only).

- [ ] **Step 1: Write failing tests in `test_device.py`, `test_walkctl.py`, `test_adaptive_probe.py`**
- [ ] **Step 2: Run targeted tests to verify RED**
- [ ] **Step 3: Implement shared `Device` primitives and migrate callers**
- [ ] **Step 4: Run `pytest -q tests/test_device.py tests/test_walkctl.py tests/test_adaptive_probe.py tests/test_roam.py tests/test_explore.py tests/test_checker.py`**
- [ ] **Step 5: Commit**
  `git add device.py emulator.py capture.py walkctl.py adaptive_probe.py fuzz.py roam.py explore.py checker.py tests/test_device.py tests/test_walkctl.py tests/test_adaptive_probe.py tests/test_roam.py tests/test_checker.py && git commit -m "refactor(device): restore Device as sole ADB gateway and unify keycodes, XML parsing, and bundle writes"`

---

### Task 5: Refactor `benchmark.py` onto public APIs and add Tier 2a linting parity

**Files:**
- Modify: `dispatch.py`, `session_runner.py`, `pricing.py`, `benchmark.py`
- Test: `tests/test_benchmark.py`, `tests/test_session_runner.py`

**Interfaces:**
- `dispatch`: expose public `plan_gate_only`, `plan_feedback`, `restore_worktree`, `scope_for_task`, `build_feedback`.
- `session_runner`: support multi-turn feedback hook or public `wait_for_turn(client, sid, ...)` helper so `benchmark.py` stops duplicating `poll_session` + grace wait.
- `benchmark.py`: delegate usage/rates/error classification to `usage`, `pricing`, and `model_pool`, add startup orphan-worktree pruning, and run `slop_lint.check_diff()` + `kotlin_ast_lint.check_files()` in trial verification for parity with `autoland()`.

- [ ] **Step 1: Write failing tests in `tests/test_benchmark.py` (Tier 2a slop blocker rejection + public API usage)**
- [ ] **Step 2: Run `pytest -q tests/test_benchmark.py` to verify RED**
- [ ] **Step 3: Implement refactoring**
- [ ] **Step 4: Run `pytest -q tests/test_benchmark.py tests/test_session_runner.py`**
- [ ] **Step 5: Commit**
  `git add dispatch.py session_runner.py pricing.py benchmark.py tests/test_benchmark.py tests/test_session_runner.py && git commit -m "refactor(benchmark): use public dispatch/session/pricing APIs and enforce Tier 2a lint parity"`

---

### Task 6: Frontend UI deduplication (`LiveSessionWidget`, legacy DOM removal, poll consolidation)

**Files:**
- Create: `static/js/live_widget.js`
- Modify: `static/index.html`, `static/js/core.js`, `static/js/workbench.js`, `static/js/needs.js`, `static/js/runs.js`, `static/js/proposals.js`, `static/js/review.js`, `static/js/landing.js`, `static/js/rail.js`, `static/js/budget.js`, `static/js/usage.js`
- Test: `tests/js/*.test.mjs` (Node built-in test runner) + `tests/test_server.py`

**Interfaces:**
- `static/js/live_widget.js`: shared `LiveSessionWidget` rendering transcripts, waiting forms/permissions, identity-checked submit handlers, and 409 handling across `needs.js`, `runs.js`, `proposals.js`, `review.js`.
- `static/index.html` + `workbench.js`: remove hidden `.legacy-apps` chip rows and 4 duplicate "Show all" buttons, wire Workbench header buttons directly instead of synthetic `.click()` proxying, and fix `activeKeyPage()` / multi-section key dispatch so `landing`, `queue`, and `plans` shortcuts work cleanly.
- `workbench.js` / `core.js`: share fetched `/api/pending`, `/api/proposals`, `/api/probes`, `/api/field-notes` data per tick in `WB.tickData` instead of firing 12–14 redundant requests every 2–4 s; add `encodeURIComponent(repo)` in `landing.js`; move `fmtTokens` to `core.js`.

- [ ] **Step 1: Write failing Node JS behavior tests (`node --test tests/js/*.test.mjs`) for `LiveSessionWidget`, `esc()`, `MODEL.save()` classifier repaint, and `WB.tickData` dedup**
- [ ] **Step 2: Run `node --test tests/js/*.test.mjs` to verify RED**
- [ ] **Step 3: Implement JS modules and clean up `static/index.html`**
- [ ] **Step 4: Run `node --check static/js/*.js && node --test tests/js/*.test.mjs`**
- [ ] **Step 5: Commit**
  `git add static/ tests/js/ && git commit -m "refactor(ui): extract LiveSessionWidget, remove legacy hidden DOM shims, and deduplicate polling"`

---

### Task 7: Split `tests/test_server.py`, fix `mkdtemp` leaks, add `pyproject.toml` & CI checks

**Files:**
- Modify: `tests/test_server.py`, `tests/test_device.py`, `tests/test_walkctl.py`, `tests/test_emu_gate.py`, `tests/test_review.py`, `.github/workflows/ci.yml`
- Create: `tests/test_routes_autopilot.py`, `tests/test_routes_proposals.py`, `tests/test_routes_landings.py`, `tests/test_routes_runs.py`, `pyproject.toml`

**Interfaces:**
- Move route integration tests out of `tests/test_server.py` into `tests/test_routes_*.py`; replace the ~247 brittle HTML/CSS/JS source-string assertions in `tests/test_server.py` with HTTP API assertions + Node JS behavior tests (`tests/js/*.test.mjs`).
- Fix all unrestored `appstate.*` mutations in test `setUp()` methods (use `addCleanup` / `tearDown`) and replace leaked `tempfile.mkdtemp()` calls with `TemporaryDirectory` / `addCleanup(shutil.rmtree, ...)`.
- Add `pyproject.toml` (project metadata, Python `>=3.12`, pytest configuration) and update `.github/workflows/ci.yml` to run `pytest -q`, `node --check static/js/*.js`, and `node --test tests/js/*.test.mjs`.

- [ ] **Step 1: Verify `tests/js/*.test.mjs` covers the UI invariants previously pinned by regexes**
- [ ] **Step 2: Split `tests/test_server.py` into `tests/test_routes_*.py`, add `addCleanup` to `mkdtemp`/global overrides, create `pyproject.toml`, update `.github/workflows/ci.yml`**
- [ ] **Step 3: Run full verification: `pytest -q && node --check static/js/*.js && node --test tests/js/*.test.mjs`**
- [ ] **Step 4: Commit**
  `git add pyproject.toml .github/workflows/ci.yml tests/ && git commit -m "chore(tests,ci): split test_server by route domain, clean temp dirs, add pyproject.toml and JS CI checks"`
