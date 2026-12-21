# Foreman Desktop Phase 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship a GTK4 + WebKitGTK desktop launcher that owns the Foreman server while its window is open, plus a desktop entry to launch it.

**Architecture:** A new `desktop.py` module holds testable launch planning and a `ManagedServer` child-process lifecycle, then a thin lazy-imported GTK window. `foreman.py` gains `app` and `install-desktop` subcommands. Closing the window kills the server's process group; an already-running Foreman is attached to instead of duplicated.

**Tech Stack:** Python 3.12+ standard library, GTK 4 / WebKitGTK 6 via PyGObject (system `/usr/bin/python3`), `unittest`/pytest.

**Spec:** `docs/superpowers/specs/2026-12-22-foreman-desktop-phase1-design.md`

## Global Constraints

- Standard library only for imports at module load; no third-party Python dependency.
- GTK/WebKit imports lazy inside `run_app`, never at `desktop.py` import time.
- `server.py` API/serve behaviour unchanged.
- No new packages; launcher uses `/usr/bin/python3` when it has `gi`.
- Server child runs in its own session so closing the app can kill its process group.

## Review Focus

- A second app launch must attach to the running Foreman and must not kill it on close.
- An unrelated service on the preferred port must not be probed as Foreman or killed; pick a free port.
- Stopping the app must also stop child processes the server spawned (process group), and stop must be idempotent.
- A server that exits during startup must surface the log tail instead of hanging.
- Paths with spaces in the installed `.desktop` Exec line must stay launchable.

---

### Task 1: Launch probing and planning

**Files:**
- Create: `desktop.py`
- Test: `tests/test_desktop.py`

**Interfaces:**
- Produces: `APP_ID = "io.github.crowleysimon.Foreman"`, `HOST_DEFAULT = "127.0.0.1"`, `PORT_DEFAULT = 8766`.
- Produces: `is_foreman_running(host: str, port: int, timeout: float = 0.5) -> bool`.
- Produces: `port_in_use(host: str, port: int, timeout: float = 0.3) -> bool`.
- Produces: `free_port(host: str) -> int`.
- Produces: `LaunchPlan` dataclass with `host`, `port`, `url`, `spawn: bool`; `plan_launch(host: str, port: int) -> LaunchPlan`.
- Produces: `serve_command(python: str, host: str, port: int) -> list[str]`.

- [ ] **Step 1:** Write failing tests in `tests/test_desktop.py` using real local HTTP servers on ephemeral ports: a Foreman-shaped `/api/status`, a non-Foreman JSON response, and a closed port; assert `is_foreman_running`, `plan_launch` attach/spawn/free-port cases, and `serve_command` contents.
- [ ] **Step 2:** Run `/usr/bin/python3 -m pytest tests/test_desktop.py -q`; expect import failure for missing `desktop`.
- [ ] **Step 3:** Implement the constants and pure helpers in `desktop.py`; `plan_launch` attaches only when `is_foreman_running` is true, otherwise reuses the port when free and picks `free_port` when occupied.
- [ ] **Step 4:** Run the test file; expect pass.
- [ ] **Step 5:** Commit only `desktop.py` and `tests/test_desktop.py`.

### Task 2: Owned server child lifecycle

**Files:**
- Modify: `desktop.py`
- Test: `tests/test_desktop.py`

**Interfaces:**
- Consumes: `serve_command`, `is_foreman_running`, `port_in_use`.
- Produces: `class DesktopError(RuntimeError)`; log path helper `default_log_path() -> Path`.
- Produces: `class ManagedServer`: `__init__(host: str, port: int, command: list[str] | None = None, log_path: Path | None = None, python: str | None = None)`; `start(timeout: float = 30.0) -> str`; `stop() -> None`; attributes `url`, `log_path`, `port`; `start` raises `DesktopError` with the log tail when the child exits early or readiness times out.

- [ ] **Step 1:** Write failing tests: a temp fake server script (serves `/api/status`, stores its PID and a spawned `sleep` child PID) starts via injected command; `start()` returns a Foreman-recognised URL; `stop()` kills both PIDs, frees the port, and is safe to call twice. Also test early-exit `DesktopError` includes child output, and that `log_path` is written.
- [ ] **Step 2:** Run the tests; expect failure for missing `ManagedServer`.
- [ ] **Step 3:** Implement `ManagedServer` with `subprocess.Popen(..., start_new_session=True, stdin=DEVNULL)`, append log file, poll `/api/status` until timeout, and process-group SIGTERM then SIGKILL on stop.
- [ ] **Step 4:** Run the test file; expect pass.
- [ ] **Step 5:** Commit only the changed files.

### Task 3: GTK window and CLI wiring

**Files:**
- Modify: `desktop.py`, `foreman.py`
- Create: `static/foreman.svg`
- Test: `tests/test_desktop.py`

**Interfaces:**
- Consumes: `plan_launch`, `ManagedServer`, `DesktopError`, constants.
- Produces: `run_app(host: str = HOST_DEFAULT, port: int = PORT_DEFAULT) -> int` (lazy GTK imports, re-exec fallback to `/usr/bin/python3` when `gi`/Gtk4/WebKit6 is missing).
- Produces: `foreman.cmd_app(args) -> int` and `foreman.cmd_install_desktop(args) -> int`; subcommands `app [--host] [--port]` and `install-desktop`.
- Produces: `window` attaches to existing server without owning it; owns and stops a spawned server on `close-request` and application shutdown; startup errors show an error window with the log tail.

- [ ] **Step 1:** Write failing CLI-wiring tests patching `desktop.run_app` / `desktop.install_desktop_entry` and calling `foreman.main(["app", "--port", "9999"])` and `foreman.main(["install-desktop"])`; assert the captured arguments. Also assert the SVG asset exists and contains `<svg`.
- [ ] **Step 2:** Run them; expect failure (unknown subcommand / missing funcs).
- [ ] **Step 3:** Implement `run_app` + GTK window (single-instance `Gtk.Application`, `WebKit.WebView`, title binding, error window) and wire `foreman.py` subcommands; add the SVG icon.
- [ ] **Step 4:** Run the test file; expect pass.
- [ ] **Step 5:** Smoke-test on the live desktop: start `app` in the background, verify `/api/status` is Foreman, kill the window process, verify the server child is gone and the port is free.
- [ ] **Step 6:** Commit only the changed files.

### Task 4: Desktop entry installation and docs

**Files:**
- Modify: `desktop.py`, `README.md`
- Test: `tests/test_desktop.py`

**Interfaces:**
- Consumes: `APP_ID`, `HOST_DEFAULT`, `PORT_DEFAULT`.
- Produces: `desktop_entry_text(python: str, foreman_py: Path) -> str`; `install_desktop_entry(data_home: Path | None = None, python: str | None = None) -> tuple[Path, Path]` writing `$XDG_DATA_HOME/applications/foreman.desktop` and `$XDG_DATA_HOME/icons/hicolor/scalable/apps/foreman.svg`.

- [ ] **Step 1:** Write failing tests: install into a temp `data_home`; assert the desktop file has `Type=Application`, `Exec=` pointing at the absolute `foreman.py` with `app`, `Icon=foreman`, `StartupWMClass=io.github.crowleysimon.Foreman`; assert the SVG was copied; assert `desktop_entry_text` quotes a path containing spaces.
- [ ] **Step 2:** Run them; expect failure.
- [ ] **Step 3:** Implement entry generation/quoting and installation (creating XDG directories, copying icon); update README Workbench/CLI section with `foreman.py app` and `install-desktop`.
- [ ] **Step 4:** Run the full suite `/usr/bin/python3 -m pytest -q`; expect pass.
- [ ] **Step 5:** Run `/usr/bin/python3 foreman.py install-desktop` once to register on this machine.
- [ ] **Step 6:** Commit only the changed files.
