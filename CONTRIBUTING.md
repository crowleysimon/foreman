# Contributing to Foreman

Contributions are welcome. Foreman orchestrates autonomous edits and merges across multiple Android repositories, so correctness, fail-closed safety gates, and test coverage come first.

## Local setup

1. Clone the repository:
   ```bash
   git clone https://github.com/crowleysimon/foreman.git
   cd foreman
   ```
2. Python 3.12+ is required. Foreman has no third-party runtime dependencies; `pytest` is used for running tests:
   ```bash
   pip install pytest
   ```
3. Optional: copy `foreman.json.example` to `foreman.json` for local device/app testing (never commit `foreman.json` or `secrets.json`), and follow `vendor/README.md` if you need `tt9-v64.0.apk` for local emulator walks.

## Verification

Run the test suite before submitting a pull request:

```bash
pytest -q
```

If you modify front-end scripts under `static/js/`, also verify syntax if Node.js is installed:

```bash
node --check static/js/*.js
```

## Guidelines

- Target the `main` branch and keep pull requests focused on a single fix or improvement.
- Keep `foreman` free of third-party runtime Python dependencies (standard library only).
- Never commit personal device serials, local paths, OpenCode credentials, run bundles, or downloaded APKs (`foreman.json`, `secrets.json`, `vendor/*.apk` are gitignored).
- Add or update unit tests in `tests/` for all behavioral changes, and avoid introducing hardcoded user paths so tests pass cleanly in CI.

## License

By contributing to Foreman, you agree that your contributions will be licensed under the [Apache License, Version 2.0](LICENSE).
