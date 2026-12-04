# Vendored Tools (Not Committed)

Foreman's Tier 3 emulator gate and `emu-prepare` command use **Traditional T9 (TT9)** (`v64.0`) to give the Android emulator hardware-keypad parity (Back-as-erase, standard phone digit layout, and deterministic ABC input mode).

Because Traditional T9 is third-party software licensed under **GPLv3**, its APK binary is not redistributed in this repository (`vendor/*.apk` is gitignored).

## Installing `tt9-v64.0.apk` locally

1. Download the `v64.0` APK from the official Traditional T9 releases page:
   <https://github.com/sspanak/tt9/releases>
2. Save it to `vendor/tt9-v64.0.apk` inside your `foreman` checkout.
3. Verify the pinned SHA-256 checksum:

```bash
sha256sum vendor/tt9-v64.0.apk
# Expected:
# 4fe191d25a6c8fadab44abc018d44e40c0b21f6b4477e80f5a030dacff6786dd  vendor/tt9-v64.0.apk
```

Once placed there, `python3 foreman.py emu-prepare` and Tier 3 auto-landing will automatically install and configure it on `emulator-5554`.
