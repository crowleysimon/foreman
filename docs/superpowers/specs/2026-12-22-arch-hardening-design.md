# Foreman Architectural Hardening — Design

Date: 2026-12-22
Status: Draft for approval

## Intent and Why

Foreman has grown into a ~25.4k LOC Python 3.12+ stdlib orchestrator with a ~10k LOC vanilla HTML/CSS/JS workbench and 1,411 tests. While its verification invariants ("unmeasured is failed", separate test/lint gates, `infra_failed` vs `failed` fault separation, blind emulator walks) are strong, rapid growth has introduced live production bugs, concurrency races across HTTP/orchestrator/CLI boundaries, porous agent trust boundaries, 4 overlapping device-driving stacks, tight `server.py <-> orchestrator.py` coupling, and brittle JS/test debt.

This design covers a three-phase hardening program (P0 -> P1 -> P2) executed in an isolated git worktree (`arch-hardening`) without changing Foreman's zero-third-party-runtime-dependency contract.

## Goals

- **P0 (Bugs, Security, Critical Races):** Eliminate active runtime crashes and infinite loops, close HTTP/CLI injection and CSRF/WebKit holes, and fix the highest-risk locking, CAS, and git-branch races.
- **P1 (Data Root, Isolation, Trust Boundaries, Budgets):** Separate mutable runtime state into `FOREMAN_DATA_DIR`, isolate agent coding/repair/autoland execution onto `git worktree`s with verify-before-commit semantics, add cross-process emulator locking and per-repo worker concurrency, narrow read-only AI session capabilities, enforce `budget.py` caps, and close startup reconciliation gaps.
- **P2 (Decoupling, Consolidation, UI & Test/CI Hygiene):** Replace `server.py <-> orchestrator.py` bidirectional host binding with an explicit `AppContext`, unify duplicated failover/device/benchmark logic, deduplicate frontend live-session widgets and polling, replace brittle static JS string-pinning tests with real Node behavior + API tests, and add `pyproject.toml` + JS/lint checks to CI.

## Non-Goals

- Adding third-party Python runtime dependencies or a frontend JS bundler/build step.
- Replacing OpenCode as the external session service.
- Changing target Android app repository layouts or `family-ui` guidelines.

## Constraints

- Python 3.12+ standard library only at runtime (`node` is permitted in dev/CI for JS syntax/unit tests; PyGObject/GTK4/WebKitGTK remain optional lazy imports for `foreman.py app`).
- Existing `foreman.json`, `runs/`, `batches/`, `proposals/`, `usage/`, and state JSON schemas remain readable by upgraded Foreman without manual migration.
- No production code changes land without TDD (failing test first, verified red, minimal green, full-suite verification).

## Approaches Considered

1. **Rewrite onto FastAPI / SQLite / React** — rejected: violates the zero-dependency stdlib + no-build constraint and throws away battle-tested atomic JSON/git/Gradle invariants.
2. **Patch P0 bugs only and defer P1/P2** — rejected: leaves the `server <-> orchestrator` global coupling, in-place git mutations, 4 overlapping device stacks, and repo-root state sprawl intact, causing future changes to regress.
3. **Phased P0 -> P1 -> P2 hardening in place on stdlib/vanilla JS (Selected)** — fixes immediate bugs and security holes first on a green baseline, then moves state/execution onto clean boundaries (`DATA_DIR`, `worktree`, `AppContext`), then consolidates duplicated subsystems and test/CI infrastructure.

## Architectural Decisions

### Phase P0 — Immediate Bugfixes, Security & Critical Concurrency
- **Broken endpoints & state bugs:** Parse `qs` in `GET /api/metrics`; preserve `last_prune` in `autopilot.load_state()`; inspect `entries[].status` inside `pruning._is_active_json()`; repaint `classifier-model-select` / `classifier-model-variant` in `rail.js:MODEL.save()`; strip `[...]` around IPv6 hosts in `server._host_is_local()`.
- **HTTP & CLI validation:** Require `_SHA_RE` + `--` separator on `/api/batches/{bid}/diff` `commits=`; reject `.` / `..` segments and enforce `.resolve().is_relative_to(...)` on all path-mapped routes; enforce a 1 MiB body limit in `_json_body()` and route all POST handlers through it; enforce port-aware `Origin` / `Sec-Fetch-Site` checks and emit `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, and `Content-Security-Policy` headers; restrict non-HTTP schemes and attach `decide-policy` to popup views in `desktop.py`; shell-escape `walkctl.cmd_type()`, reject leading `-` in `.foreman-test`, and verify `TT9_SHA256` in `emulator.install_tt9()`.
- **Concurrency & git safety:** Serialize `dispatch.poll_once()` saves via `_BATCH_LOCK`/CAS without holding `_BATCH_LOCK` across network I/O in `start_entry()`; protect `_AUTOLAND_WAITING`, `_LANDING`, and `_PROVE_QUEUED` transitions under `_DISPATCH_LOCK` and discard `_PROVE_QUEUED` in `finally` after execution; lock `landing.revert_commit()` and `undo_landing()` properly with rollback on failure; verify `current_branch == WORK_BRANCH` before tamper resets; add explicit `timeout=` to all `git` subprocess calls; wrap `JSONDecodeError` into `ServiceError` in `opencode_client._request()`.
- **Baseline test stability:** Fix `tests/test_desktop.py`'s `wait_gone()` zombie-process handling in Linux PID namespaces so `ManagedServerTest.test_starts_waits_and_stops_the_whole_process_group` reports true process termination reliably.

### Phase P1 — Runtime Data Root, Worktrees, Cross-Process Locking & Trust Boundaries
- **Runtime data root (`appstate.DATA_DIR`):** Introduce `appstate.data_dir()` resolved via `FOREMAN_DATA_DIR` env var -> auto-detected legacy `FOREMAN_ROOT` when `foreman.json` or `runs/` already exists there -> `$XDG_DATA_HOME/foreman` (default `~/.local/share/foreman`). Keep code/asset paths (`static/`, `config/`, `vendor/`) on `FOREMAN_ROOT`. Redirect `_sweep_fallback` state dir and `benchmark.BENCH_DIR` through `DATA_DIR`. Add `os.fsync()` to `appstate.write_json()`, add file locks (`RepoLock` / `fcntl.flock`) around `foreman.json` config writers and `DecisionStore.put()`, and simplify `tests/__init__.py` to override `DATA_DIR` via a clean `appstate.set_data_dir()` hook.
- **Worktree-isolated execution & verify-before-commit:** Move coding, proving, repair, and autoland execution off the user's primary target checkout onto managed `git worktree`s (`<repo>/.foreman-worktree` or under `DATA_DIR/worktrees/<repo>`), keeping the user's working checkout untouched. Defer final `git commit` on `foreman/work` until proof + gate pass (or clean-reset any failed-attempt commit before retry), so broken/unverified commits never accumulate on `foreman/work`. Ensure `factory.plan_feature()` writes inside `RepoLock` on an isolated branch or refuses dirty trees cleanly.
- **Cross-process emulator lease & concurrent prover:** Replace process-local `emu_gate.EMU_LOCK` with a file-backed lock + lease metadata (`DATA_DIR/locks/emulator-5554.lock`) respected by `server`, `orchestrator`, `emu_gate`, `probe`, `adaptive_probe`, `fuzz`, and `roam`, and keep the lease held while an async probe owns the emulator. Replace single-threaded `_prove_loop` with a bounded `ThreadPoolExecutor` (e.g. `max_workers=max(2, reg.max_concurrent)`) that serializes per-repo tasks while allowing independent repos to build/prove concurrently.
- **Trust boundaries, caps & reconcilers:** Restrict read-only OpenCode stages (`critique`, `critique_review`, `autoland_review`, `auto_answer`, `probe`, `emu_gate`) to scoped repo read permissions without unconstrained `shell: *` write access where unnecessary; enforce real `cost_cap_usd` and `device_minutes_cap` tracking in `budget.start_run()` with `abort_run()` polling; add startup reconcilers for `budget.py` and `factory.py`; check `test_count > 0` in `gate.py` and clear stale JUnit XML before Gradle runs.

### Phase P2 — Structural Refactoring, Consolidation & Test/CI Hygiene
- **Decouple `server.py` <-> `orchestrator.py`:** Introduce `AppContext` holding config/state accessors, locks, caches, and client factories; pass `AppContext` to `Orchestrator` and declarative route handlers, removing `bind_host()`, `_h(...)`, and the ~55 private re-exports. Eliminate `O(R*B)` / `O(T*B)` directory rescans via an in-memory indexed cache invalidated on writes.
- **Consolidate duplicated pipelines:**
  - Extract a single `model_pool.run_with_free_failover()` helper used by `dispatch`, `critique`, `auto_answer`, and `orchestrator`, add time-decay to `model_pool` outcome stats, tighten `_UNAVAILABLE_RE`/`_RATE_LIMIT_RE`, and generalize `pricing.py` holiday calculation beyond 2026.
  - Restore `device.py` as the sole ADB gateway and `bundle.py` as the sole bundle writer: route `walkctl.py`, `adaptive_probe.py`, `fuzz.py`, and `roam.py`/`explore.py` (retained as CLI-only) through shared keycodes, shared `uiautomator` XML parsing, and `Device.launch()`, while fixing `walkctl` dark-mode cleanup and `Probe` route tagging.
  - Refactor `benchmark.py` to use public `dispatch`/`pricing`/`usage`/`model_pool` APIs and `session_runner` multi-turn support, and enable Tier 2a (`slop_lint` + `kotlin_ast_lint`) in benchmark grading.
- **Frontend, tests & CI:**
  - Remove legacy hidden `.legacy-apps` / duplicate "Show all" DOM shims from `static/index.html` and `workbench.js`, extract a shared `LiveSessionWidget` across `needs.js`/`runs.js`/`proposals.js`/`review.js`, and collapse redundant 2s/4s polls into a single state sync cycle.
  - Split `tests/test_server.py` by domain (`test_routes_*.py`), replace the ~247 brittle JS/HTML source-string tests with real `node` unit tests for JS helpers + HTTP API tests, replace leaked `tempfile.mkdtemp()` calls with `TemporaryDirectory`, add `pyproject.toml`, and run `node --check static/js/*.js` + JS unit tests in `.github/workflows/ci.yml`.

## Left to Execution Plans

- Exact module signatures, step-by-step TDD test cases, and commit boundaries are specified in:
  - `docs/superpowers/plans/2026-12-22-arch-hardening-p0.md`
  - `docs/superpowers/plans/2026-12-22-arch-hardening-p1.md`
  - `docs/superpowers/plans/2026-12-22-arch-hardening-p2.md`
