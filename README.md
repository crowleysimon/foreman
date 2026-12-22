<div align="center">

# Foreman

**Autonomous QA, visual review, and gated auto-landing workbench for compact Android keypad apps.**

[![CI](https://github.com/crowleysimon/foreman/actions/workflows/ci.yml/badge.svg)](https://github.com/crowleysimon/foreman/actions/workflows/ci.yml)
![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

</div>

<p align="center">
  <img src="docs/screenshots/workbench-attention.png" width="880" alt="Foreman Attention workbench showing registered apps, Plan & Queue bar, landings on foreman/work, and handset Field Notes" />
</p>

<p align="center">
  <img src="docs/screenshots/workbench-autopilot.png" width="435" alt="Foreman Autopilot & Models view showing quota pacing, free model pool, and scheduling controls" />&nbsp;
  <img src="docs/screenshots/workbench-usage.png" width="435" alt="Foreman Token & Cost Usage view breaking down orchestration spend by stage, model, and repo" />
</p>

Foreman is the QA and delivery orchestrator behind the [keypad Android app suite](https://github.com/crowleysimon/family-ui). Compact keypad phones such as the Doov R77 Pro and Qin F25 combine a small portrait display with a physical D-pad, numeric T9 keypad, and `Call`/`Back` buttons. Foreman drives real devices and a TT9-configured Android emulator with hardware keycodes, collects screenshot/hierarchy/logcat bundles, coordinates AI-assisted critiques and fixes on isolated `foreman/work` branches, and refuses to land any change onto `main` unless deterministic tests, lint, emulator checks, and an independent adversarial review all pass.

## How it works

- **Device & emulator probing (`roam.py`, `probe.py`, `walkctl.py`, `emulator.py`):** Captures deterministic run bundles (`shots/`, `xml/`, `keys.ndjson`, `logcat.txt`, `notes.json`, `meta.json`) using physical hardware keycodes and Traditional T9 emulator parity (`640x960 @ 320 dpi`, `Back` as erase, phone-order digits, ABC input mode).
- **Visual review & proposals (`bundle.py`, `decisions.py`, `reviewfindings.py`, `critique.py`, `critique_review.py`):** Inspect screenshots side by side in light/dark mode, confirm defects into per-repo queues, or run read-only critique sessions filtered by a skeptical peer reviewer.
- **Feature Factory & plans (`factory.py`, `plans.py`):** Decompose new feature requests into ordered tasks under `docs/plans/` and track device checklists without dirtying target app repositories.
- **Proof-driven dispatch (`dispatch.py`, `runner.py`, `proof.py`, `auto_answer.py`):** Spawns OpenCode coding sessions on `foreman/work`, proves fixes via red-green test reversion measured from JUnit XML, and routes parked agent questions through a fail-closed two-agent resolver or escalates them to **Needs You**.
- **Gated 4-tier auto-landing (`landing.py`, `gate.py`, `emu_gate.py`, `checker.py`, `autoland_review.py`, `repair.py`):**
  1. **Significance guard (`significance.py`):** Holds manifest permission additions, dependency edits, or cross-repo changes for human sign-off.
  2. **Red-green & Gradle gate (`proof.py`, `gate.py`):** Verifies the mutation proof and runs `:app:testDebugUnitTest` and `:app:lintDebug` as separate Gradle invocations.
  3. **Targeted emulator gate (`emu_gate.py`, `checker.py`):** Rebuilds `:app:assembleDebug`, walks changed UI flows on `emulator-5554`, and checks layout bounds, hint-bar/header geometry, and logcat crashes/ANRs.
  4. **Adversarial review & Field Notes (`autoland_review.py`, `fieldnotes.py`):** Audits the diff and screenshots against the app spec and `guidelines.md`, writes handset verification notes, and merges cleanly (or invokes bounded self-repair on `foreman/work`).
- **Conventional Commit hygiene (`runner.py`, `repair.py`):** Commits landed onto target app repositories use clean `<type>(<scope>): <summary>` (or `<type>: <summary>`) subjects (≤80 chars, using component/feature scopes rather than the repo name) and keep internal identifiers in a `Foreman-Task:` body trailer.
- **Quota-aware Autopilot & free-model failover (`autopilot.py`, `quota.py`, `model_pool.py`, `pricing.py`, `usage.py`):** Schedules unattended work around OpenCode Go rolling/weekly/monthly quotas, off-peak pricing windows, disk headroom, and automatic free-tier model failover.

## Quickstart

Foreman runs on the Python 3.12+ standard library with zero third-party runtime dependencies.

1. **Clone and configure:**

   ```bash
   git clone https://github.com/crowleysimon/foreman.git
   cd foreman
   cp foreman.json.example foreman.json
   ```

   Edit `foreman.json` to set your target app checkout paths (defaults to `~/Development/<App>`) and replace `"YOUR_DEVICE_SERIAL"` with your `adb devices` serial (or leave blank to default to `emulator-5554`).

2. **Start the local workbench:**

   ```bash
   python3 foreman.py serve
   ```

   Open `http://127.0.0.1:8766`.

   Or run it as a desktop app (GTK4 + WebKitGTK) that starts the server with its window and stops it when the window closes:

   ```bash
   python3 foreman.py app
   python3 foreman.py install-desktop   # add Foreman to the app menu
   ```

   Closing the desktop window stops the server and its orchestration; use `serve` for a headless server.

3. **Optional — Android emulator & Traditional T9 setup:**

   Follow [vendor/README.md](vendor/README.md) to download `tt9-v64.0.apk` (GPLv3) and verify its SHA-256, then prepare your `F25` AVD:

   ```bash
   python3 foreman.py emu-prepare
   python3 foreman.py emu-sanity --smoke
   ```

4. **Optional — Autonomous OpenCode sessions:**

   Foreman discovers a local OpenCode V2 service via `opencode debug paths state`, or via `FOREMAN_OPENCODE_URL` and `FOREMAN_OPENCODE_PASSWORD`.

## Workbench & CLI overview

The web UI (`static/index.html`, `static/js/workbench.js`) is organized into four views:

- **Attention:** Cross-app summary of parked **Needs You** forms/permissions, unlanded `foreman/work` branches, open proposals, unsynced handset Field Notes, active runs, and the Feature Factory bar.
- **Apps:** Per-app workspace tabs (**Overview**, **Work**, **Screenshots**, **Landings & Notes**) for dispatching fixes, inspecting diffs/proofs/live logs, triaging captures, and landing or discarding branches.
- **Autopilot & Models:** Quota meters, user-reserve controls, off-peak scheduling, executor/reviewer model selection, free-pool discovery, cross-app pattern propagation (`patterns.py`), and budget digests (`budget.py`).
- **Usage:** Token and cost breakdown by stage, model, repository, tier, and source, plus a reference list-price comparison chart across current major and newer/smaller models.
- **Model benchmark (`benchmark.py`):** supports frozen, reproducible multi-repo suites under `config/benchmark_suites/` (`--suite default` with 3 representative easy/medium/hard tasks, or `--suite full` with 6) where each case pins its own repo, `base_sha`, task snapshot, and brief template (plus ad-hoc `--repo` runs). Defaults to `--max-attempts 1` and a `--max-cost 4.0` USD guard (`0` disables), and aborts immediately on HTTP 402 billing errors. Runs the real proof and gate flow on isolated detached worktrees per model, reporting cost per successful task, failures/rejections, speed, and OpenCode Go plan quota consumption (for `opencode-go` models), plus a per-task matrix and saved diffs. Paid and free models are scored and ranked separately (free models on correctness and speed only), with `--weights` and `--rank-by` controls, incremental JSON checkpoints, and live progress output.

Useful CLI subcommands in `foreman.py`:

```bash
python3 foreman.py serve [--host 127.0.0.1] [--port 8766] [--probe-serial SERIAL]
python3 foreman.py app [--host 127.0.0.1] [--port 8766]
python3 foreman.py install-desktop
python3 foreman.py roam --app Clock --app-root ~/Development/Clock --pkg com.crowleysimon.clock --activity .MainActivity --out runs/walk-1
python3 foreman.py brief --repo Clock --task Clock:review:abcd
python3 foreman.py prove --repo Clock --app-root ~/Development/Clock --task Clock:review:abcd
python3 foreman.py benchmark --suite default --models opencode-go/deepseek-v4.1-flash,opencode-go/kimi-k3.1-pro
python3 foreman.py emu-prepare [--no-boot]
python3 foreman.py emu-sanity [--smoke]
python3 foreman.py usage [--days 30] [--by role]
```

## Running tests

Install `pytest` and run the suite (runs offline with fake OpenCode, git, Gradle, and adb harnesses; no real device, `foreman.json`, `vendor/tt9-v64.0.apk`, or sibling checkouts required):

```bash
pip install pytest
pytest -q
```

Or with the standard library runner:

```bash
python3 -m unittest discover -s tests -t .
```

## Part of the keypad suite

Foreman targets [`family-ui`](https://github.com/crowleysimon/family-ui) (including the shared [keypad-first engineering guidelines](https://github.com/crowleysimon/family-ui/blob/main/docs/guidelines.md)) and the thirteen companion keypad Android apps:

- [Browser](https://github.com/crowleysimon/browser) — WebView browser with host ad-blocking & reader mode
- [Calendar](https://github.com/crowleysimon/calendar) — System calendar with Agenda, Day, and Month views
- [Clock](https://github.com/crowleysimon/clock) — Alarms, timers, and stopwatch
- [Contacts](https://github.com/crowleysimon/contacts) — System address book with T9 search
- [Files](https://github.com/crowleysimon/files) — Local file manager and document picker
- [Gallery](https://github.com/crowleysimon/gallery) — Local photo and video gallery
- [Games](https://github.com/crowleysimon/games) — Offline keypad games shelf (Sudoku, 2048)
- [Launcher](https://github.com/crowleysimon/launcher) — 9-slot home screen launcher
- [Notes](https://github.com/crowleysimon/notes) — Voice-first local notes and checklists
- [Panel](https://github.com/crowleysimon/panel) — Notification & quick-settings panel
- [Podcasts](https://github.com/crowleysimon/podcasts) — Offline-capable podcast player
- [RSS](https://github.com/crowleysimon/rss) — Local RSS/Atom feed reader
- [Weather](https://github.com/crowleysimon/weather) — Local-first forecasts and radar

## License

Licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE) for the full text, and [THIRD_PARTY.md](THIRD_PARTY.md) for optional external tool notices.

- [CONTRIBUTING.md](CONTRIBUTING.md)
- [SECURITY.md](SECURITY.md)
