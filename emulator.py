"""The agent-ready TT9 emulator rig: prepare it, and prove it is still so.

Two commands own this module, and the split is deliberate:

* `emu-prepare` -- makes the F25 AVD agent-ready (TT9 installed, selected,
  configured in device parity, family geometry). Idempotent; run it after
  every fresh boot.
* `emu-sanity` -- proves the rig still *is* agent-ready, as named checks,
  optionally with the end-to-end typing smoke inside TT9's own
  TestInputActivity. Exit 1 on any failed check, so agents and scripts gate
  on it like any other foreman instrument.

Why this exists: the §11 device walkthrough was the only gate that caught
TT9-IME interplay (Back-as-erase, OK-as-IME-action, digit remap, and -- the
one that bites agents -- Gboard silently replacing TT9 so apps' hint bars
start lying). The 2026-11-05 spike proved the whole class reproduces on the
stock F25 AVD once TT9 is installed with device-parity prefs, and that
`adb shell input keyevent` reaches it as hardware T9 keys. Findings,
mechanism, and screenshots: `family/2026-11-05-tt9-emulator-spike.md`.

Three parity settings are non-negotiable, because the platform answers
differently than the handsets and TT9 cannot tell:

* `key_backspace = 4` (KEYCODE_BACK) -- TT9 leaves the Backspace hotkey unset
  on an emulator (it sees a virtual hardware DEL key), while the handsets
  assign Back. Without it, Back exits the screen instead of erasing.
* `pref_upside_down_keys = false` -- TT9 *deliberately* flips digit keycodes
  to PC-numpad order when it detects an emulator
  (`SwitchUpsideDownKeys.DEFAULT = HardwareInfo.IS_EMULATOR` in
  tt9-v64.0). The handsets type 2 = abc, and so must an agent test.
* `pref_input_mode = 1` (MODE_ABC) -- TT9 persists the last-used typing mode,
  and Pound (which walks press as a keypad key) is its default
  next-input-mode hotkey. One walk that cycles into 123 leaves the mode shared
  state: key 2 then inserts a literal digit in every later run, which is
  behaviourally identical to Gboard and was misreported as a Gboard takeover.
  Pinning ABC keeps the smoke's letter contract deterministic and
  dictionary-free; `sanity` reports mode drift as `letter-mode`.

adb root is required to read/write TT9's shared_prefs; the google_apis
image the F25 AVD runs grants it. On a user build the pref checks name
that directly instead of reporting an unreadable store as "unset".

adb access lives in `device.Device` exclusively; this module composes it.
"""
from __future__ import annotations

import hashlib
import os
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import appstate
from device import Device, DeviceError, Refusal, connect

# The IME, exactly as `ime list -s -a` spells it -- not the launcher package.
TT9_PKG = "io.github.sspanak.tt9"
TT9_IME_ID = "io.github.sspanak.tt9/.ime.TraditionalT9"
TT9_TEST_INPUT = "io.github.sspanak.tt9/.preferences.screens.debug.TestInputActivity"

# The vendored APK, pinned by content: a re-download that drifts is a
# decision, not an accident.
VENDOR_APK = Path(__file__).resolve().parent / "vendor" / "tt9-v64.0.apk"
TT9_SHA256 = "4fe191d25a6c8fadab44abc018d44e40c0b21f6b4477e80f5a030dacff6786dd"

# The family's F25 walk geometry (foreman README: 640x960 / 320 dpi). The
# AVD itself boots with stale overrides (1280x800 @ 160) and must be reset
# on every fresh boot.
EMU_W, EMU_DPI = "640x960", 320

PREFS_PATH = f"/data/data/{TT9_PKG}/shared_prefs/{TT9_PKG}_preferences.xml"
PREF_BACKSPACE = "key_backspace"
PREF_UPSIDE_DOWN = "pref_upside_down_keys"
PREF_INPUT_MODE = "pref_input_mode"

# TT9's typing modes (InputMode.MODE_* in tt9-v64.0). Only the mode id is
# persisted; a walk that presses Pound (TT9's next-input-mode hotkey) cycles
# it and TT9 saves the result, so the mode is shared run state, not a
# per-session setting. ABC is the rig's fixed letter mode: it needs no
# dictionary and makes the smoke's "key 2 types a letter" contract stable.
MODE_PREDICTIVE = 0
MODE_ABC = 1
MODE_123 = 2
MODE_NAMES = {MODE_PREDICTIVE: "predictive", MODE_ABC: "abc",
              MODE_123: "123"}

# How long to wait for the focused field to be served by TT9's input view.
# `ime set` and `settings` can report TT9 while the field is still bound to
# the previous IME (or to nothing) for a moment; typing in that window sends
# the key straight to the EditText, which looks exactly like a Gboard digit.
IME_BIND_TIMEOUT_S = 5.0


def _default_emu_bin() -> Path:
    """Resolve Android `emulator` binary from SDK env vars or standard SDK path."""
    for var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        sdk = os.environ.get(var, "").strip()
        if sdk:
            cand = Path(sdk) / "emulator" / "emulator"
            if cand.is_file():
                return cand
    return Path.home() / "Android" / "Sdk" / "emulator" / "emulator"


# The emulator binary and AVD on this machine (foreman README conventions);
# a custom SDK layout is CLI --flag territory, kept out of the library.
EMU_BIN = _default_emu_bin()
EMU_AVD = "F25"
EMU_SERIAL = "emulator-5554"

# Keycodes, one source for every agent-driven walk (framework KeyEvent).
# Digits are KEYCODE_0..9 = 7..16; T9's other roles: Call=5, Back=4,
# star=17, pound=18, D-pad=19..22, OK/center=23, space=62.
KEYCODES = {
    "0": 7, "1": 8, "2": 9, "3": 10, "4": 11,
    "5": 12, "6": 13, "7": 14, "8": 15, "9": 16,
    "star": 17, "pound": 18, "up": 19, "down": 20, "left": 21, "right": 22,
    "ok": 23, "call": 5, "back": 4, "space": 62, "home": 3, "del": 67,
}


def compose(word: str) -> list[int]:
    """A digit word's keypad presses as keycodes, e.g. `compose("2026")`.
    Only digits spell here (multi-key helpers live in the probes); any
    other character raises, because silently dropping a key is how the IME
    contracts stop meaning (the hint bar promised digits stay literal and
    TT9 decided otherwise -- both observed on hardware)."""
    out = []
    for ch in word:
        code = KEYCODES.get(ch)
        if code is None or ch not in "0123456789":
            raise Refusal(f"compose(): unknown digit key {ch!r}")
        out.append(code)
    return out


# --------------------------------------------------------------------------
# prepare
# --------------------------------------------------------------------------

def wait_boot(dev: Device, timeout_s: int = 240) -> None:
    """Wait for `sys.boot_completed=1`. Budgeted so a hung boot is a Refusal
    naming the bound, never a silent hang inside an agent loop."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if dev.run("shell", "getprop", "sys.boot_completed").strip() == "1":
            return
        time.sleep(3)
    raise Refusal(f"emulator did not report boot within {timeout_s}s")


def apply_geometry(dev: Device) -> None:
    """F25 geometry for agent walks: 640x960 @ 320 dpi."""
    dev.run("shell", "wm", "size", EMU_W)
    dev.run("shell", "wm", "density", str(EMU_DPI))


def current_geometry(dev: Device) -> tuple[str, str]:
    """The (size, density) override actually in force, as wm prints them --
    empty token when there is no override."""
    out = dev.run("shell", "wm", "size") + "\n" + dev.run("shell", "wm", "density")
    size = re.search(r"Override size:\s*(\S*)", out)
    dens = re.search(r"Override density:\s*(\S*)", out)
    return (size.group(1).strip() if size else "",
            dens.group(1).strip() if dens else "")


def current_ime(dev: Device) -> str:
    """The default IME id in force, stripped."""
    return dev.run(
        "shell", "settings", "get", "secure", "default_input_method"
    ).strip()


def select_ime(dev: Device) -> None:
    """Make TT9 the default IME, and mean it: the selection is read back.

    Every path that restarts TT9 (force-stop, config reload, crash) hands
    the IME slot to whatever else is installed -- usually Gboard, whose
    acceptance makes the apps' hint bars lie. Selection without read-back
    is exactly that failure wearing a green exit code, so it is refused.
    """
    dev.run("shell", "ime", "enable", TT9_IME_ID)
    dev.run("shell", "ime", "set", TT9_IME_ID)
    got = current_ime(dev)
    if got != TT9_IME_ID:
        raise DeviceError(
            f"ime set reported success but the default IME is {got!r}; "
            "TT9 cannot be selected -- check `ime list -s -a`")


def verify_apk_sha256(apk: Path, expected: str = TT9_SHA256) -> None:
    """Verify an APK's SHA-256 digest matches the pinned checksum."""
    digest = hashlib.sha256()
    with apk.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    actual = digest.hexdigest()
    want = expected.lower()
    if actual != want:
        raise DeviceError(
            f"TT9 apk checksum mismatch for {apk}: expected {want}, got {actual}"
        )


def install_tt9(dev: Device, apk: Path = VENDOR_APK) -> None:
    """The vendored TT9, idempotently: a present install is left alone.

    Rerunning `adb install -r` on every prepare loop is harmless to the
    package but re-runs TT9's first-run stamping (hotkeys version), which
    resets the very parity prefs this rig manages -- so skip when present.
    """
    if not apk.is_file():
        raise Refusal(f"TT9 apk missing: {apk}")
    if dev.installed(TT9_PKG):
        return
    verify_apk_sha256(apk, TT9_SHA256)
    dev.install(apk)


def ensure_root(dev: Device) -> None:
    """adb root, verified by a fresh shell reading its uid, because the
    parity prefs live under /data/data and a user build (or an
    already-user adbd) makes every grep below quietly read nothing.
    `adb root` restarts adbd, so the check happens after the restart, not
    on its banner text."""
    try:
        dev.run("root", timeout=30)
    except DeviceError as exc:
        raise DeviceError(
            f"adb root refused: {exc}; the F25 AVD must run a google_apis "
            "image for the TT9 parity prefs to be readable") from None
    time.sleep(2)
    uid = dev.run("shell", "id", "-u").strip()
    if uid != "0":
        raise DeviceError(
            f"adb root did not produce a root shell (uid={uid or 'unknown'}); "
            "the F25 AVD must run a google_apis image for the TT9 parity "
            "prefs to be readable")


def _prefs_file_exists(dev: Device) -> bool:
    try:
        dev.run("shell", "test", "-f", PREFS_PATH)
        # test(1) prints nothing; exit 0 = present. run() raises DeviceError
        # on exit 1 = absent, which is the answer, not an adb failure.
        return True
    except DeviceError as exc:
        if "exited 1:" in str(exc):
            return False
        raise  # anything else (no root, lost device) must not read as absent


def seed_prefs_file(dev: Device) -> None:
    """Force TT9's prefs file into existence with one real keystroke.

    TT9 creates its settings store on first real input, not first install,
    so a fresh install has no file to patch until something is typed. The
    TestInput activity is TT9's own: one digit, one field, no network, no
    human input surface. The foreground confirmation from launch() keeps a
    failed start from typing into a different app entirely.
    """
    dev.launch(TT9_PKG, ".preferences.screens.debug.TestInputActivity")
    time.sleep(1.0)
    dev.keyevent(KEYCODES["1"])
    time.sleep(1.0)
    dev.force_stop(TT9_PKG)
    if not _prefs_file_exists(dev):
        raise DeviceError(
            f"TT9 prefs file still absent after a seeded keystroke "
            f"({PREFS_PATH}) -- TT9 processed no input, read logcat")


def _q(expr: str) -> str:
    """One arg as the device's shell must finally see it: adb joins the argv
    into one line and hands it to the guest shell, which eats bare double
    quotes -- so a pattern with spaces (`name="x" value="..."`) arrives as
    TWO broken words and grep reports the second as a missing FILE (measured
    on the F25 AVD). Single quotes survive that hop."""
    return "'" + expr + "'"


def _string_pref(dev: Device, name: str) -> str | None:
    """The value inside `name="x">...< /string`, or None when the key is
    absent. A read that failed for another reason (no root, lost device)
    raises -- absence must never be manufactured out of an error."""
    try:
        out = dev.run("shell", "grep", "-oE",
                      _q(f'name="{name}">[^<]*</string>'), PREFS_PATH).strip()
    except DeviceError as exc:
        if "exited 1:" in str(exc):  # grep's "no match"
            return None
        raise
    m = re.fullmatch(rf'name="{name}">([^<]*)</string>', out)
    return m.group(1) if m else None


def _boolean_pref(dev: Device, name: str) -> bool | None:
    """True/False from `name="x" value="..."`, or None when absent. With
    several same-named entries (a rewrite gone wrong), the LAST wins --
    that is Android's own SharedPreferences read order -- so parsing keeps
    the source of truth honest instead of re.search-ing the first
    conveniently."""
    try:
        out = dev.run("shell", "grep", "-oE",
                      _q(f'name="{name}" value="(true|false)"'),
                      PREFS_PATH)
    except DeviceError as exc:
        if "exited 1:" in str(exc):
            return None
        raise
    found = re.findall(r'value="(true|false)"', out)
    if not found:
        return None
    return found[-1] == "true"


def _int_pref(dev: Device, name: str) -> int | None:
    """An `<int name="x" value="N" />` pref, or None when the key is absent.
    As in `_boolean_pref`, the LAST match wins: duplicates are possible after
    a bad rewrite, and Android reads the last one."""
    try:
        out = dev.run("shell", "grep", "-oE",
                      _q(f'name="{name}" value="-?[0-9]+"'), PREFS_PATH)
    except DeviceError as exc:
        if "exited 1:" in str(exc):
            return None
        raise
    found = re.findall(r'value="(-?[0-9]+)"', out)
    return int(found[-1]) if found else None


def apply_parity_prefs(dev: Device) -> None:
    """Write the device-parity prefs into TT9's store, and restart TT9 so
    they load. TT9 keeps its prefs in memory; only a process restart reloads
    them -- and the restart drops it as the active IME (observed: Gboard
    reappears silently), so re-selection afterwards is part of the write,
    not a courtesy step. Root is established and verified first: a pref
    written to nowhere is the worst failure shape this can have.
    """
    ensure_root(dev)

    if not _prefs_file_exists(dev):
        seed_prefs_file(dev)

    back = _string_pref(dev, PREF_BACKSPACE)
    if back == "4":
        pass  # idempotent re-run
    elif back == "0":
        # TT9 v64.0 stamps the store on first input with 0 (KEYCODE_UNKNOWN)
        # to mean "unset": rewrite to KEYCODE_BACK in place.
        dev.run("shell", "sed", "-i",
                _q('s|name="key_backspace">0</string>'
                   '|name="key_backspace">4</string>|'), PREFS_PATH)
    elif back is None:
        dev.run("shell", "sed", "-i",
                _q('s|</map>|<string name="key_backspace">4</string></map>|'),
                PREFS_PATH)
    else:
        raise DeviceError(
            f"{PREF_BACKSPACE} is {back!r}: unexpected; set TT9 Keypad > "
            "Select Hotkeys > Backspace to the Back key by hand")

    if _boolean_pref(dev, PREF_UPSIDE_DOWN) is not False:
        # Absent (TT9 applies its emulator default only to untouched prefs,
        # so the store carries no entry) or true (an earlier run persisted
        # it): rewrite an existing value, else insert.
        dev.run("shell", "sed", "-i",
                _q('s|name="pref_upside_down_keys" value="true"'
                   '|name="pref_upside_down_keys" value="false"|'),
                PREFS_PATH)
        if _boolean_pref(dev, PREF_UPSIDE_DOWN) is not False:
            dev.run("shell", "sed", "-i",
                    _q('s|</map>|<boolean name="pref_upside_down_keys" '
                       'value="false" /></map>|'), PREFS_PATH)
        if _boolean_pref(dev, PREF_UPSIDE_DOWN) is not False:
            raise DeviceError(
                f"{PREF_UPSIDE_DOWN} did not land as false -- inspect "
                f"{PREFS_PATH}")

    # Pin the letter mode. TT9 persists the last-used mode across process
    # restarts and across apps, and Pound -- which walks press as a keypad
    # key -- is its default next-input-mode hotkey. A walk that cycles into
    # 123 leaves TT9 there for every later run, where key 2 inserts a literal
    # digit and looks exactly like a Gboard takeover from the outside. Mode
    # is run state, not a deliberate operator setting (unlike a hotkey), so
    # reset it unconditionally.
    if _int_pref(dev, PREF_INPUT_MODE) != MODE_ABC:
        # `[0-9][0-9]*`, not `[0-9]*`: plain sed reads a bare `?` literally,
        # and an empty match would rewrite the wrong text. Requiring one
        # digit keeps this a real in-place rewrite, not a duplicate insert.
        dev.run("shell", "sed", "-i",
                _q(f's|name="{PREF_INPUT_MODE}" value="[0-9][0-9]*"'
                   f'|name="{PREF_INPUT_MODE}" value="{MODE_ABC}"|'),
                PREFS_PATH)
        if _int_pref(dev, PREF_INPUT_MODE) != MODE_ABC:
            dev.run("shell", "sed", "-i",
                    _q(f's|</map>|<int name="{PREF_INPUT_MODE}" '
                       f'value="{MODE_ABC}" /></map>|'), PREFS_PATH)
        if _int_pref(dev, PREF_INPUT_MODE) != MODE_ABC:
            raise DeviceError(
                f"{PREF_INPUT_MODE} did not land as {MODE_ABC} (ABC) -- "
                f"inspect {PREFS_PATH}")

    dev.force_stop(TT9_PKG)
    select_ime(dev)


def boot_emulator(emu_bin: Path = EMU_BIN, avd: str = EMU_AVD,
                  adb_path: str | None = None,
                  serial: str = EMU_SERIAL, boot_timeout_s: int = 300) -> None:
    """Boot the AVD detached (it outlives this CLI so agent sessions keep
    driving it), wait until it is attached and booted. Refusal when the
    binary is missing or the boot overruns its bound; DeviceError cannot
    reach the caller from the boot loop, it is folded into the retry.
    """
    import subprocess
    resolved_adb = adb_path or appstate.ADB_DEFAULT
    if not emu_bin.is_file():
        raise Refusal(f"emulator binary missing: {emu_bin}")
    argv = [str(emu_bin), "-avd", avd, "-no-snapshot-load",
            "-no-boot-anim", "-no-audio"]
    p = subprocess.Popen(argv, cwd="/tmp", stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    deadline = time.monotonic() + boot_timeout_s
    while time.monotonic() < deadline:
        time.sleep(3)
        try:
            dev = connect(Path(resolved_adb), serial)
            wait_boot(dev, timeout_s=60)
            return
        except (Refusal, DeviceError):
            if p.poll() is not None:
                raise Refusal(
                    f"emulator process exited during boot (code {p.returncode})")
            continue
    raise Refusal(f"emulator {avd} not attached within {boot_timeout_s}s")


def prepare(adb_path: str | None = None,
            apk: Path = VENDOR_APK,
            serial: str = EMU_SERIAL) -> Device:
    """End-to-end: connect, geometry, install, IME, parity prefs. Order is
    the point: geometry first (a wrong shape breaks every dpad walk even
    with a good IME), install (idempotent), IME selection, then parity
    prefs, which restart and re-select TT9 as their own final steps."""
    dev = connect(Path(adb_path or appstate.ADB_DEFAULT), serial)
    apply_geometry(dev)
    install_tt9(dev, apk)
    select_ime(dev)
    apply_parity_prefs(dev)
    return dev


# --------------------------------------------------------------------------
# sanity
# --------------------------------------------------------------------------

def sanity(dev: Device, smoke: bool = False) -> list[tuple[str, bool, str]]:
    """Named checks in report order. The list IS the report; the CLI prints
    it and maps failures to exit 1. No check raises: a rig that answers
    "fine except X" beats one that died on X.

    The functional smoke (smoke=True) is the only check that can catch the
    Gboard-takeover regression while it is happening end-to-end: in TT9,
    key 2 composes letters; in Gboard it inserts the digit 2. All other
    checks read state; this one reads behavior.
    """
    results: list[tuple[str, bool, str]] = []

    size, dens = current_geometry(dev)
    results.append(("geometry", (size, dens) == (EMU_W, str(EMU_DPI)),
                    f"override is {size or 'none'} @ {dens or 'none'} dpi"))

    results.append(("tt9-installed", dev.installed(TT9_PKG),
                    f"pm list answers for {TT9_PKG}"))

    ime = current_ime(dev)
    results.append(("ime-is-tt9", ime == TT9_IME_ID,
                    f"default IME is {ime or 'none'}"))

    # The pref checks share one readable-store gate: without root they must
    # say "unreadable" loudly, not "unset" (which would read as APPLY THE
    # PREFS when the fix is the image). Any named-read failure lands as a
    # failed check, keeping sanity's no-raises contract honest.
    try:
        ensure_root(dev)
        back = _string_pref(dev, PREF_BACKSPACE)
        ud = _boolean_pref(dev, PREF_UPSIDE_DOWN)
        mode = _int_pref(dev, PREF_INPUT_MODE)
    except DeviceError as exc:
        detail = f"prefs unreadable: {exc}"
        results.append(("back-erases", False, detail))
        results.append(("phone-digit-order", False, detail))
        results.append(("letter-mode", False, detail))
    else:
        results.append(("back-erases", back == "4",
                        f"{PREF_BACKSPACE} is {back if back is not None else 'unset'}"))
        results.append(
            ("phone-digit-order", ud is False,
             f"{PREF_UPSIDE_DOWN} is {ud if ud is not None else 'unset'}"))
        # None is TT9's untouched-store default, predictive; only 123 breaks
        # the smoke's letter contract, and naming it here keeps the report
        # truthful when the IME is TT9 but the mode is numeric.
        mode_detail = (f"{mode} ({MODE_NAMES[mode]})"
                       if mode in MODE_NAMES else
                       ("unset (TT9 defaults to predictive)" if mode is None
                        else str(mode)))
        results.append(("letter-mode", mode != MODE_123,
                        f"{PREF_INPUT_MODE} is {mode_detail}"))

    if smoke:
        results.append(_smoke_typing(dev))
    return results


# The TestInput label the smoke anchors on (uiautomator XML, TT9 v64.0):
# the plain-text field, deliberately -- the numeric fields above it accept
# key 2 as a literal digit no matter whose IME is live, so they cannot
# distinguish TT9 from Gboard.
SMOKE_LABEL = "Text (unspecified)"


def _ime_label(method: str) -> str:
    """A bound-method id with the one package agents actually recognise
    named, so a report says "Gboard" and not only a LatinIME class path."""
    return f"{method} (Gboard)" if "inputmethod.latin" in method else method


def _ime_state(dev: Device) -> tuple[str, bool | None]:
    """The input method actually serving the focused field, and whether its
    input view is up. This is `dumpsys input_method`, not
    `settings get secure default_input_method`: selection and binding are
    different, and the smoke's key goes to the bound one."""
    out = dev.run("shell", "dumpsys", "input_method")
    method = re.search(r"mCurMethodId=(\S+)", out)
    shown = re.search(r"mInputShown=(true|false)", out)
    bound = method.group(1) if method else ""
    if bound == "null":
        bound = ""
    return (bound, None if shown is None else shown.group(1) == "true")


def _wait_for_tt9_input(dev: Device) -> str:
    """Wait until TT9 is bound to the focused field and its view is up.
    Returns '' when ready, else a detail naming what is bound instead."""
    deadline = time.monotonic() + IME_BIND_TIMEOUT_S
    while True:
        method, shown = _ime_state(dev)
        if method == TT9_IME_ID and shown is not False:
            return ""
        if time.monotonic() >= deadline:
            state = "unknown" if shown is None else str(shown).lower()
            return (f"TT9's input view did not come up within "
                    f"{IME_BIND_TIMEOUT_S:g}s (bound method "
                    f"{_ime_label(method) or 'unknown'}, shown={state})")
        time.sleep(0.25)


def _smoke_why(dev: Device) -> str:
    """Name the state that made key 2 produce a digit. Gboard, a stale
    binding, and TT9-in-123 all insert the same character, so the bound IME
    and the persisted mode are the only evidence that separates them;
    guessing Gboard from the digit alone is how this rig blamed a healthy
    emulator for a walk's leftover mode."""
    try:
        bound, shown = _ime_state(dev)
    except DeviceError:
        bound, shown = "", None
    try:
        selected = current_ime(dev)
    except DeviceError:
        selected = ""
    try:
        mode = _int_pref(dev, PREF_INPUT_MODE)
    except DeviceError:
        mode = None
    mode_detail = (f"{PREF_INPUT_MODE} is "
                   f"{mode if mode is not None else 'unset'}")

    if bound and bound != TT9_IME_ID:
        return (f"the system is bound to {_ime_label(bound)}, not TT9"
                " (IME takeover)")
    if selected and selected != TT9_IME_ID:
        return (f"the default IME is {_ime_label(selected)}, not TT9"
                " (IME takeover)")
    if mode == MODE_123:
        return ("TT9 is in 123 (numeric) mode, not a letter mode; press # to"
                " cycle back, emu-prepare pins ABC")
    if bound == TT9_IME_ID:
        if shown is False:
            return (f"TT9 is selected but its input view is not shown "
                    f"({mode_detail}) -- read logcat")
        return (f"TT9 is bound and {mode_detail}, a letter mode, yet key 2"
                " did not compose -- read logcat")
    return ("neither the selected nor the bound IME could be read; not"
            " enough evidence to blame Gboard")


def _smoke_typing(dev: Device) -> tuple[str, bool, str]:
    """One keystroke, read back from the field we tapped. Anchored on TT9
    v64.0's TestInput labels; a TT9 update that renames them must be named
    here, not silently skipped."""
    outcome: tuple[str, bool, str]
    try:
        # An AVD that has been idle is asleep, and a sleeping screen swallows
        # the first tap (measured on this rig, 2026-11-08, after two idle
        # days). Wake, wait until the power state says Awake, and dismiss the
        # keyguard, so the probe measures the IME and not the power state.
        dev.run("shell", "input", "keyevent", "KEYCODE_WAKEUP")
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if "mWakefulness=Awake" in dev.run("shell", "dumpsys", "power"):
                break
            time.sleep(0.5)
        dev.run("shell", "wm", "dismiss-keyguard")
        time.sleep(0.5)
        dev.launch(TT9_PKG, ".preferences.screens.debug.TestInputActivity")
        time.sleep(1.5)
        bounds = _smoke_field_bounds(dev)

        def type_once() -> tuple[str, str]:
            """(field text, problem). A problem means the attempt is not
            evidence about key 2: no TT9 input view took the tap."""
            cx, cy = _center(bounds)
            problem = ""
            for _ in range(2):
                dev.run("shell", "input", "tap", str(cx), str(cy))
                time.sleep(0.5)
                problem = _wait_for_tt9_input(dev)
                if not problem:
                    break
            else:
                return "", problem
            # The field may hold a composing word from an earlier probe;
            # erase it until the smoke's own keystroke is the only text.
            for _ in range(12):
                dev.keyevent(KEYCODES["del"])
            time.sleep(0.5)
            dev.keyevent(KEYCODES["2"])
            time.sleep(1.0)
            return _field_text_at_bounds(dev, bounds), ""

        def attempt() -> tuple[str, str]:
            text, problem = type_once()
            if problem or text:
                return text, problem
            # A waking screen can still eat the first tap; one retry keeps a
            # power-state race from reading as an IME failure.
            time.sleep(1.0)
            return type_once()

        text1, problem = attempt()
        if not problem and text1.lstrip(" ").isdigit():
            # TT9 is bound and in a letter mode, so a single literal digit
            # is not a diagnosis: a concurrent restart can drop one
            # keystroke before the IME rebinds. One clean attempt separates
            # that transient from a persistent wrong behaviour.
            try:
                letter_mode = _int_pref(dev, PREF_INPUT_MODE) != MODE_123
            except DeviceError:
                letter_mode = False
            if letter_mode:
                time.sleep(1.0)
                text1, problem = type_once()

        if problem:
            outcome = ("smoke-2-types-letters", False,
                       f"could not type into TT9: {problem}")
        elif not text1 or text1.lstrip(" ").isdigit():
            outcome = ("smoke-2-types-letters", False,
                       f"key 2 produced {text1!r}: {_smoke_why(dev)}")
        else:
            dev.keyevent(KEYCODES["back"])
            time.sleep(1.0)
            text2 = _field_text_at_bounds(dev, bounds)
            outcome = ("smoke-2-types-letters",
                       len(text2) < len(text1),
                       f"key 2 composed {text1!r}; Back -> {text2!r}")
        return outcome
    except (DeviceError, Refusal) as exc:
        return ("smoke-2-types-letters", False, f"could not drive TT9: {exc}")
    finally:
        # Room for the next instrument: the smoke's target was TT9's own
        # TestInput -- the smoke must not leave it in the foreground, or the
        # next launch's foreground readback is TT9, not the app the caller
        # asked about (measured on this rig, 2026-11-06).
        try:
            dev.keyevent(KEYCODES["home"])
            time.sleep(0.5)
        except DeviceError:
            pass  # the report above is the answer; cleanup never masks it


def _smoke_field_bounds(dev: Device, max_swipes: int = 6) -> str:
    """Bounds of the EditText under the SMOKE_LABEL heading. The label and
    its field only exist in the dump once scrolled into view, so swipe
    until found -- a bounded refusal beats a probe typed into the wrong
    field."""
    for _ in range(max_swipes):
        bounds = _edittext_after_label(_uiautomator(dev), SMOKE_LABEL)
        if bounds is not None:
            return bounds
        dev.run("shell", "input", "swipe", "320", "800", "320", "300")
        time.sleep(0.8)
    raise Refusal(
        f"TT9 smoke: no field under '{SMOKE_LABEL}' after {max_swipes} swipes"
        " -- TT9 build changed the TestInput labels, re-anchor the smoke")


def _edittext_after_label(xml: str, label: str) -> str | None:
    """The bounds of the first EditText following a TextView carrying the
    label -- the TestInput layout's heading->field pairing."""
    nodes = list(_nodes(xml))
    for i, node in enumerate(nodes):
        if node.kind == "TextView" and label in node.text:
            for later in nodes[i + 1:i + 4]:
                if later.kind == "EditText":
                    return later.bounds
    return None


def _center(bounds: str) -> tuple[int, int]:
    m = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", bounds.strip())
    if not m:
        raise Refusal(f"uiautomator bounds are not parseable: {bounds!r}")
    x1, y1, x2, y2 = (int(g) for g in m.groups())
    return ((x1 + x2) // 2, (y1 + y2) // 2)


def _field_text_at_bounds(dev: Device, bounds: str) -> str:
    """The text in the EditText occupying exactly these bounds. Matched by
    bounds instead of "first non-empty": the numeric fields above keep
    earlier probe digits, and a composing word never moves the bounds."""
    for node in _nodes(_uiautomator(dev)):
        if node.kind == "EditText" and node.bounds == bounds:
            return node.text
    return ""


class _Node:
    """One uiautomator node in the terms the smoke asks about."""
    __slots__ = ("kind", "text", "bounds")

    def __init__(self, el: ET.Element):
        self.kind = el.get("class", "").rsplit(".", 1)[-1]
        self.text = el.get("text", "")
        self.bounds = el.get("bounds", "")


def _nodes(xml: str) -> list[_Node]:
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise Refusal(f"uiautomator XML unparseable ({exc})") from None
    return [_Node(el) for el in root.iter("node")]


def _uiautomator(dev: Device) -> str:
    return dev.uiautomator_text()
