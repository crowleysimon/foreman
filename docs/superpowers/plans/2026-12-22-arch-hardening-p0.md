# Architecture Hardening P0 — Bugs, Security & Critical Concurrency Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminate verified live bugs, close HTTP/CLI/WebKit security vulnerabilities, and fix critical concurrency and git-branch races on a green test baseline.

**Architecture:** Seven focused, test-first tasks targeting `routes_autopilot.py`, `autopilot.py`, `pruning.py`, `static/js/rail.js`, `server.py`, `routes_runs.py`, `routes_proposals.py`, `routes_landings.py`, `desktop.py`, `walkctl.py`, `runner.py`, `emulator.py`, `dispatch.py`, `orchestrator.py`, `landing.py`, `opencode_client.py`, and `tests/test_desktop.py`. Each task adds failing regression tests first, implements minimal fixes, and commits cleanly.

**Tech Stack:** Python 3.12+ standard library, vanilla JS + Node syntax check, `pytest` / `unittest`.

**Spec:** `docs/superpowers/specs/2026-12-22-arch-hardening-design.md`

## Global Constraints

- Python 3.12+ standard library only at runtime; no third-party runtime dependencies.
- All existing JSON schemas on disk remain backward-compatible.
- No production code written before a failing test is observed.
- Every task leaves `pytest -q` (and `node --check static/js/*.js` when JS changes) green.

## Review Focus

- `GET /api/metrics?days=7` must work without `UnboundLocalError`, and `days=bad` must fall back to `30`.
- `autopilot.update_state` must preserve `last_prune` across reloads so pruning runs daily, not every 2 seconds.
- `dispatch.poll_once()` must never overwrite an `aborted` entry when HTTP polling races with `POST .../abort`.
- `commits=--stdin` or `commits=--all` on `/api/batches/{bid}/diff` must be rejected with `400`, never passed as git flags.
- `Host: [::1]:8766` must be accepted as local, while cross-port `Origin` / `Sec-Fetch-Site: cross-site` POSTs are rejected with `403`.

---

### Task 1: Fix baseline PID-namespace zombie check in `tests/test_desktop.py`

**Files:**
- Modify: `tests/test_desktop.py`

**Interfaces:**
- Modifies: `wait_gone(pid: int, timeout: float = 3.0) -> bool`

- [ ] **Step 1: Verify current failure**
  Run: `pytest -q tests/test_desktop.py::ManagedServerTest::test_starts_waits_and_stops_the_whole_process_group`
  Confirm failure is `server child survived stop` when child is already dead/zombie (`Z` state in `/proc/<pid>/stat`).
- [ ] **Step 2: Update `wait_gone` in `tests/test_desktop.py`**
  Check `/proc/<pid>/stat` (when `/proc` exists) so a process in `'Z'`/`'X'` state counts as terminated (not alive), alongside `ProcessLookupError` from `os.kill(pid, 0)`.
- [ ] **Step 3: Run `tests/test_desktop.py`**
  Run: `pytest -q tests/test_desktop.py`
  Expected: PASS (all tests in `test_desktop.py`).
- [ ] **Step 4: Commit**
  `git add tests/test_desktop.py && git commit -m "test(desktop): treat zombie state as terminated in wait_gone"`

---

### Task 2: Fix live production bugs (`metrics`, `autopilot`, `pruning`, `rail.js`, IPv6 `Host`)

**Files:**
- Modify: `routes_autopilot.py`, `autopilot.py`, `pruning.py`, `static/js/rail.js`, `server.py`
- Test: `tests/test_autopilot.py`, `tests/test_pruning.py`, `tests/test_server.py`

**Interfaces:**
- `routes_autopilot.handle_get`: parse `qs = api.parse_qs(api.urlparse(req.path).query)` inside `GET /api/metrics`.
- `autopilot.load_state() -> dict`: include `"last_prune": str(raw.get("last_prune") or "")` alongside existing keys.
- `pruning._is_active_json(path: Path) -> bool`: also return `True` if any item in `raw.get("entries")` has `status` in `_ACTIVE_STATUSES`.
- `server._host_is_local(host_header: str) -> bool`: strip `[` and `]` when parsing IPv6 bracketed host (`[::1]:8766` -> `::1`).
- `static/js/rail.js`: in `MODEL.save()` `finally`, re-enable/repaint `classifier-model-select` and `classifier-model-variant` (via `MODEL.repaintClassifier(MODEL.classifierCurrent)`).

- [ ] **Step 1: Write failing tests**
  - In `tests/test_server.py`: test `GET /api/metrics?days=7` returns `200` JSON, and test `GET /api/status` with `Host: [::1]:8766` returns `200`.
  - In `tests/test_autopilot.py`: test `autopilot.update_state(lambda s: s.__setitem__("last_prune", "2026-12-22T00:00:00Z"))` followed by `autopilot.load_state()` retains `"last_prune"` and `autopilot.prune_due(...)` returns `False`.
  - In `tests/test_pruning.py`: test `_is_active_json` returns `True` for a batch JSON with `{"entries": [{"status": "running"}]}`.
- [ ] **Step 2: Run targeted tests to verify RED**
  Run: `pytest -q tests/test_autopilot.py tests/test_pruning.py -k "last_prune or active_json"` and `pytest -q tests/test_server.py -k "metrics or ipv6"`
- [ ] **Step 3: Implement minimal fixes in all 5 files**
  Also run `node --check static/js/rail.js`.
- [ ] **Step 4: Run targeted tests to verify GREEN**
- [ ] **Step 5: Commit**
  `git add routes_autopilot.py autopilot.py pruning.py static/js/rail.js server.py tests/test_autopilot.py tests/test_pruning.py tests/test_server.py && git commit -m "fix: resolve /api/metrics crash, infinite prune loop, active batch pruning, IPv6 host check, and classifier UI lock"`

---

### Task 3: Harden HTTP path safety, JSON body parsing, git ref validation & CSRF/security headers

**Files:**
- Modify: `server.py`, `routes_runs.py`, `routes_proposals.py`, `routes_landings.py`, `routes_autopilot.py`, `desktop.py`
- Test: `tests/test_server.py`, `tests/test_desktop.py`

**Interfaces:**
- `server.ForemanRequestHandler._json_body(self, max_bytes: int = 1_048_576)`: validate non-negative `Content-Length <= max_bytes` (413 if exceeded), parse JSON, require `dict`. Route all POST JSON parsing in `routes_*.py` through `req._json_body()`.
- `server.safe_child_path(base_dir: Path, *parts: str) -> Path | None`: reject `""`, `"."`, `".."`, NUL, and verify `.resolve().is_relative_to(base_dir.resolve())`. Use on `_RUN_RE`, `_SHOT_RE`, `_DEC_RE`, `_BATCH_RE`, `_BATCH_DIFF_RE`, `_ABORT_RE`, `_LIVE_RE`, `_ANSWER_RE`, `_CRITIQUE_*`, `_PROBE_*`, `_REPAIR_*`, `_LANDING_*`, `_PATTERN_*`.
- `routes_runs.py` `/api/batches/{bid}/diff`: parse `parse_qs(urlparse(req.path).query).get("commits", [""])[0]`, accept only `_SHA_RE` tokens, and invoke `["git", "-C", str(root), "show", "--stat", "--patch", "--", c]`.
- `server._origin_is_local(origin_header: str, host_header: str = "") -> bool` + `Sec-Fetch-Site` check in `_deny_foreign_origin()`: reject `Sec-Fetch-Site: cross-site` and require `Origin` port to match `Host` port (when `Origin` is present and `Host` specifies a port, or default port 80).
- `server._send` / `_file`: emit `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, and a strict `Content-Security-Policy` (`default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'`).
- `desktop.py`: allow only same-origin `http://127.0.0.1:<port>/...` inside WebKit; ignore `file://`, `data:`, `javascript:` navigations; connect `decide-policy` on `popup_view` in `on_create`.

- [ ] **Step 1: Write failing security tests**
  - `/api/batches/<id>/diff?commits=--stdin` returns `400`.
  - `/api/runs/..` and `/api/runs/foo/shots/..png` return `400`.
  - POST with JSON array `[]` to `/api/proposals/sync`, `/api/queue/sync`, `/api/batches/dispatch` returns `400` (not `500`/exception).
  - POST with `Content-Length > 1_048_576` returns `413`.
  - POST with `Origin: http://localhost:3000` (different port than `Host: 127.0.0.1:<port>`) or `Sec-Fetch-Site: cross-site` returns `403`.
  - Responses include `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Content-Security-Policy`.
- [ ] **Step 2: Run tests to verify RED**
- [ ] **Step 3: Implement HTTP & WebKit hardening across `server.py`, `routes_*.py`, `desktop.py`**
- [ ] **Step 4: Run `pytest -q tests/test_server.py tests/test_desktop.py`**
- [ ] **Step 5: Commit**
  `git add server.py routes_runs.py routes_proposals.py routes_landings.py routes_autopilot.py desktop.py tests/test_server.py tests/test_desktop.py && git commit -m "security: harden HTTP path/body/git validation, CSRF origin port checks, headers, and WebKit policy"`

---

### Task 4: Harden CLI/ADB argument safety & APK checksum verification

**Files:**
- Modify: `walkctl.py`, `runner.py`, `emulator.py`, `opencode_client.py`
- Test: `tests/test_walkctl.py`, `tests/test_runner.py`, `tests/test_emulator.py`, `tests/test_opencode_client.py`

**Interfaces:**
- `walkctl._shell_escape_input_text(text: str) -> str`: escape shell metacharacters (`\`, `"`, `'`, `$`, `` ` ``, `;`, `&`, `|`, `(`, `)`, `<`, `>`, `*`, `?`, `~`, `!`) and replace spaces with `%s` for `adb shell input text`. Also check non-zero `returncode` in `_adb_run` when `check=True` on state-mutating commands (`init`, `press_keys`, `cmd_type`).
- `runner.covering_test_command(repo_path: Path, test_name: str) -> list[str]`: reject `test_name` starting with `-` or containing whitespace/control chars (raise `Refusal`).
- `emulator.verify_apk_sha256(apk: Path, expected: str = TT9_SHA256) -> None`: verify SHA-256 before `install_tt9` executes `adb install`, raising `DeviceError` on mismatch.
- `opencode_client._request` & `default_service_file`: wrap `json.loads` `ValueError` into `ServiceError(0, "invalid JSON", str(exc))`, and add `timeout=10` to `subprocess.run(["opencode", "debug", "paths", "state"], ...)`.

- [ ] **Step 1: Write failing tests in `test_walkctl.py`, `test_runner.py`, `test_emulator.py`, `test_opencode_client.py`**
- [ ] **Step 2: Run tests to verify RED**
- [ ] **Step 3: Implement fixes**
- [ ] **Step 4: Run targeted tests to verify GREEN**
- [ ] **Step 5: Commit**
  `git add walkctl.py runner.py emulator.py opencode_client.py tests/test_walkctl.py tests/test_runner.py tests/test_emulator.py tests/test_opencode_client.py && git commit -m "security: escape walkctl input text, validate .foreman-test flags, verify TT9 SHA256, and harden opencode JSON/timeouts"`

---

### Task 5: Fix `dispatch.py` locking & CAS races + commit-before-verify retry pollution

**Files:**
- Modify: `dispatch.py`, `runner.py`
- Test: `tests/test_dispatch.py`, `tests/test_runner.py`

**Interfaces:**
- `dispatch.poll_once`: perform HTTP `_refresh()` per live entry outside `_BATCH_LOCK`, then acquire `_BATCH_LOCK`, reload fresh `Batch`, and apply updates only if the entry is still in `("running", "parked")` (preserving any concurrent `abort_entry` transition to `"aborted"`). Run `_restore()` under `RepoLock(b.repo)`.
- `dispatch.start_entry`: check/claim `"starting"` under `_BATCH_LOCK`, release `_BATCH_LOCK` during `check_preconditions` / OpenCode HTTP session creation / prompting, then re-acquire `_BATCH_LOCK` with CAS check (`e.status == "starting"`) to finalize `"running"` (if aborted mid-start, abort the created OpenCode session cleanly).
- `dispatch.prove_and_record`: hold `RepoLock(repo)` across both `prove_task(..., lock_held=True)` and `run_gate()`.
- `dispatch._prove_locked` & `_prove_plan_gate`: record `pre_attempt_sha` before `prove_from_tree` / `git commit`; if proof or gate fails and will retry or fail/escalate, `git reset --hard <pre_attempt_sha>` (and `git clean -fd`) so broken attempt commits never stack on `foreman/work` or leak into subsequent attempts.

- [ ] **Step 1: Write failing concurrency & retry tests in `tests/test_dispatch.py`**
  - Simulate `abort_entry()` firing during `poll_once()`'s `client.messages()` call; assert entry remains `"aborted"`.
  - Simulate failed attempt 1 followed by attempt 2; assert `foreman/work` HEAD was reset to `pre_attempt_sha` before feedback prompt is sent.
- [ ] **Step 2: Run `pytest -q tests/test_dispatch.py tests/test_runner.py` to verify RED**
- [ ] **Step 3: Implement locking, CAS, and rollback fixes**
- [ ] **Step 4: Run `pytest -q tests/test_dispatch.py tests/test_runner.py` to verify GREEN**
- [ ] **Step 5: Commit**
  `git add dispatch.py runner.py tests/test_dispatch.py tests/test_runner.py && git commit -m "fix(dispatch): serialize poll_once via CAS, release _BATCH_LOCK around HTTP I/O, and reset failed attempt commits"`

---

### Task 6: Fix `orchestrator.py` claim-set races, `_PROVE_QUEUED` duplicate enqueues & `landing.py` lock/branch guards

**Files:**
- Modify: `orchestrator.py`, `landing.py`
- Test: `tests/test_orchestrator.py`, `tests/test_landing.py`

**Interfaces:**
- `orchestrator._enqueue_autoland`: perform `_AUTOLAND_WAITING.discard(repo)` and `_LANDING.add(repo)` atomically inside `with _DISPATCH_LOCK:`; same for `_REPAIR_STARTING.discard`, `_HUNT_STARTING.discard`, and `_LANDING.discard`.
- `orchestrator._enqueue` & `_prove_loop`: guard `_PROVE_QUEUED` with `_PROVE_LOCK = threading.Lock()` and move `_PROVE_QUEUED.discard(key)` into a `finally:` block *after* `job(c)` finishes.
- `orchestrator._start_next`, `_resume_queued_critiques`, `_autopilot_tick`: reserve slot / busy-repo claim under `_DISPATCH_LOCK` before releasing lock for network calls, releasing the claim on failure.
- `landing.revert_commit`: acquire `_repo_lock(repo)` before modifying git repo or persisting revert record.
- `landing.undo_landing`: acquire `_repo_lock(rec.repo)` *before* validating `rec.status` / `rec.undone_sha`, and wrap revert + `run_gate()` in `try/except` calling `rollback_base()` on error.
- `landing.autoland` tamper reset: check `current_branch(path) == WORK_BRANCH` (else `checkout -f WORK_BRANCH`) before `git reset --hard work_tip`.
- Add `timeout=120` (configurable via `GIT_TIMEOUT_S`) to all `git` subprocess calls in `landing.py`, `runner.py`, `dispatch.py`, `orchestrator.py`, `install.py`, `factory.py`, `roam.py`, `server.py`, `benchmark.py`.

- [ ] **Step 1: Write failing tests in `tests/test_orchestrator.py` and `tests/test_landing.py`**
  - Test `_PROVE_QUEUED` still contains `key` while `job(c)` is executing, preventing duplicate enqueues on concurrent ticks.
  - Test `undo_landing()` rolls back base when `run_gate()` raises an exception.
  - Test `autoland()` checks out `foreman/work` before resetting on tampered branch switch.
- [ ] **Step 2: Run `pytest -q tests/test_orchestrator.py tests/test_landing.py` to verify RED**
- [ ] **Step 3: Implement fixes in `orchestrator.py`, `landing.py`, and git timeouts**
- [ ] **Step 4: Run `pytest -q tests/test_orchestrator.py tests/test_landing.py` to verify GREEN**
- [ ] **Step 5: Run full suite `pytest -q` and `node --check static/js/*.js`**
- [ ] **Step 6: Commit**
  `git add orchestrator.py landing.py runner.py dispatch.py install.py factory.py roam.py server.py benchmark.py tests/test_orchestrator.py tests/test_landing.py && git commit -m "fix(orchestrator,landing): eliminate claim-set TOCTOU, duplicate proof enqueues, unlocked reverts, and untimed git calls"`
