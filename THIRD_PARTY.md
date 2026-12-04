# Third-Party Notices

## Runtime dependencies

Foreman itself runs exclusively on the **Python 3 standard library** (Python Software Foundation License) and ships no bundled third-party Python packages.

## Development & test dependencies

- **pytest** — MIT License (<https://github.com/pytest-dev/pytest>), used to run the unit and integration test suite.

## Optional external software (not distributed in this repository)

- **Traditional T9 (`tt9-v64.0.apk`)** — GNU General Public License v3.0 (GPLv3) (<https://github.com/sspanak/tt9>). Used optionally by `emulator.py` and `emu_gate.py` when downloaded locally by the operator as described in [`vendor/README.md`](vendor/README.md); no APK binary is committed to or distributed with Foreman.
- **OpenCode** — Optional local coding-agent service consumed over localhost HTTP (`opencode_client.py`) when running autonomous sessions.
- **Android SDK (`adb`, `emulator`)** — Optional external Android platform tools invoked via subprocess for device/emulator walks and builds.
