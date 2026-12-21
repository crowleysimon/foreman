# Foreman Desktop Phase 1 — Design

Date: 2026-12-22
Status: Approved by Simon (inline, 2026-12-22)

## Intent and why

Foreman's workbench is a Python server (`foreman.py serve`) plus a browser UI.
When started inside an OpenCode session's systemd scope it dies with that
session, and restarting it by hand needs a terminal command. A desktop app
that owns its server and lives exactly as long as its window removes both
problems: launch from the app menu, close the window and it stops.

## Goals

- Launch from the desktop app menu or `foreman.py app`; the window shows the
  existing workbench in the system WebKitGTK view.
- The server is a child of the app. Closing the window terminates its whole
  process group, so it only runs while the app is open.
- If a Foreman server is already listening on the preferred port, attach the
  window to it instead of spawning a second one, and leave it running on
  close.
- If the preferred port is held by a non-Foreman service, start on a free
  port.
- No new packages: GTK4 + WebKitGTK 6 via the system `/usr/bin/python3`
  (which has `gi`); re-exec there once if started under another interpreter.
- `foreman.py install-desktop` writes a `.desktop` entry and icon into XDG
  user directories.

## Non-goals

- Native GTK UI rewrite (phase 2).
- Tray/background mode, autostart, Flatpak/AppImage.
- Stopping OpenCode sessions that Foreman started in the external service.

## Approaches considered

1. **Electron wrapper** — rejected: bundles Node + Chromium (~200 MB) to show
   a page the system already renders, and adds a JS build/packaging surface
   around a Python backend.
2. **Tauri/Rust shell** — rejected: extra Rust toolchain and Python sidecar
   packaging for no user-visible gain on a personal Linux app.
3. **GTK4 + WebKitGTK 6 launcher in Python** — chosen: the system libraries
   are already installed, zero third-party Python dependencies, and one
   Python process can own and stop the server child.

## Design

- `desktop.py` holds pure helpers (`host_is_foreman`, `port_in_use`,
  `free_port`, `plan_launch`, `serve_command`, `desktop_entry_text`,
  `install_desktop_entry`), `ManagedServer`, and the GTK entry
  `run_app(host, port)`.
- Server child: `sys.executable -u foreman.py serve --host H --port P` in a
  new session. stdout/stderr append to
  `$XDG_STATE_HOME/foreman/desktop.log` (default
  `~/.local/state/foreman/desktop.log`). Startup waits for `/api/status`
  to return the Foreman JSON shape (`opencode`, `max_concurrent`, `states`)
  and fails with the log tail if the child exits early.
- Window close and application shutdown send SIGTERM to the server's
  process group, wait, then SIGKILL; stop is idempotent.
- Launch planning: preferred port answers `/api/status` as Foreman → attach
  (no ownership). Occupied by something else → ephemeral free port. Free →
  preferred port.
- GTK: single-instance `Gtk.Application` (`io.github.crowleysimon.Foreman`),
  one `Gtk.ApplicationWindow` containing a `WebKit.WebView`, title follows
  the page title, default size 1320×880. A startup failure shows an error
  window with the log tail.
- Interpreter: `run_app` checks `gi` plus Gtk 4.0 and WebKit 6.0; if absent
  and `/usr/bin/python3` is a different interpreter, it re-execs
  `foreman.py app --host ... --port ...` there once (guarded by an env var),
  otherwise raises a clear error.
- CLI: `foreman.py app [--host 127.0.0.1] [--port 8766]` and
  `foreman.py install-desktop`.
- Desktop entry: `Exec=<python> "<abs>/foreman.py" app`, `Icon=foreman`
  installed to `hicolor/scalable/apps/foreman.svg`,
  `StartupWMClass=io.github.crowleysimon.Foreman`.

## Constraints

- Python 3.12+ standard library only; no third-party runtime dependency.
- GTK/WebKit imports stay lazy so `desktop.py` imports and tests run without
  a display or `gi`.
- `server.py` and its API are unchanged; only the launcher and CLI grow.

## Left to the builder

- Icon artwork, error copy, and exact readiness poll timing.
- Tests pin probing, launch planning, process-group shutdown, early-exit
  reporting, desktop-entry generation, and CLI wiring.
