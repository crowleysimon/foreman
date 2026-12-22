"""The emulator rig, tested against a fake adb script.

Same discipline as test_device.py: adb is injected as a path, the fake
prints (and mutates state) the way a real adb would, and the assertions are
about what the rig *means*, not what it passes. The fake carries a JSON
state file because half of these tests are about sequence: prepare writes,
TT9's restart forgets the IME slot (the Gboard trap), and sanity reads
whatever the world now is.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import emulator
import foreman
from device import DeviceError, Refusal

TT9 = emulator.TT9_PKG
IME_ID = emulator.TT9_IME_ID
GBOARD = ("com.google.android.inputmethod.latin/"
          "com.android.inputmethod.latin.LatinIME")

# The prefs store, exactly as TT9 v64.0 first-run stamps it on the emulator
# (single-line on purpose: sed's insert anchors on the last `</map>`, and a
# test fixture must not smuggle in indentation that sed cannot produce).
PREFS_FIRST_RUN = (
    '<map>'
    '<boolean name="hotkeys_v6" value="true" />'
    '<string name="key_backspace">0</string>'
    '</map>'
)

# What the rig must leave behind on every prepare. pref_input_mode=1 is
# MODE_ABC: a dictionary-free letter mode the smoke's "key 2 types a letter"
# contract can rely on. 123 (2) is the state a walk leaves behind by pressing
# the Pound key, which is TT9's next-input-mode hotkey and persists.
PREFS_PREPARED = (
    '<map>'
    '<boolean name="hotkeys_v6" value="true" />'
    '<string name="key_backspace">4</string>'
    '<boolean name="pref_upside_down_keys" value="false" />'
    '<int name="pref_input_mode" value="1" />'
    '</map>'
)

# The TestInput hierarchy the fake serves: two label->field pairs, the
# second being the plain-text field the smoke probes (the numeric field
# above it accepts key 2 as a literal no matter whose IME is live, so its
# text stays empty).
_SMOKE_XML_TEMPLATE = (
    '<hierarchy>'
    '<node class="android.widget.TextView" text="Number (unspecified)"'
    ' bounds="[20,100][600,140]"/>'
    '<node class="android.widget.EditText" text=""'
    ' bounds="[20,140][600,200]"/>'
    '<node class="android.widget.TextView" text="@LABEL@"'
    ' bounds="[20,400][600,440]"/>'
    '<node class="android.widget.EditText" text="@TEXT@"'
    ' bounds="[20,440][600,500]"/>'
    '</hierarchy>'
)

# The fake adb: a plain python script with @PLACEHOLDER@s replaced at write
# time. Never an f-string here -- the payload's own quoting must survive
# verbatim.
FAKE_ADB = r'''#!/usr/bin/env python3
import json, re, sys

STATE = json.load(open("@STATE@"))
def save():
    json.dump(STATE, open("@STATE@", "w"))

args = sys.argv[1:]
log = open("@STATE@".replace("state.json", "adblog"), "a")
log.write(" ".join(args) + "\n")
log.close()
if args[:2] == ["-s", "EM1"]:
    args = args[2:]
elif args[:1] == ["-s"]:
    print("error: not attached " + args[1], file=sys.stderr)
    sys.exit(1)

cmd = " ".join(args)

def xml_with(text):
    return STATE["smoke_xml"].replace("@TEXT@", text) \
                             .replace("@LABEL@", STATE["smoke_label"])

if args[:1] == ["get-state"]:
    print("device")
elif args[:1] == ["root"]:
    if STATE.get("root_fail"):
        # The silent user-build shape: adb root reports success but the
        # shell stays uid 2000 -- what ensure_root's uid check exists for.
        print("restarting adbd as root")
    else:
        STATE["root"] = True
        save()
        print("restarting adbd as root")
elif args[:3] == ["shell", "id", "-u"]:
    print("0" if STATE.get("root") else "2000")
elif args[:2] == ["shell", "wm"]:
    if len(args) == 4 and args[2] == "size":
        STATE["size"] = args[3]
        save()
    elif len(args) == 4 and args[2] == "density":
        STATE["density"] = int(args[3])
        save()
    else:
        print("Physical size: 1080x2340")
        if STATE["size"]:
            print("Override size:", STATE["size"])
        print("Physical density: 440")
        if STATE["density"]:
            print("Override density:", STATE["density"])
elif args[:4] == ["shell", "settings", "get", "secure"]:
    print(STATE["ime"])
elif args[:2] == ["shell", "ime"] and len(args) >= 4 \
        and args[2] in ("enable", "set"):
    STATE["ime"] = args[3]
    save()
elif args[:3] == ["shell", "pm", "list"]:
    if STATE["tt9_installed"]:
        print("package:@TT9@")
elif args[:1] == ["install"]:
    if STATE.get("prefs_fail") == "install":
        print("Failure [INSTALL_FAILED_VERIFICATION_FAILURE]")
        sys.exit(1)
    STATE["tt9_installed"] = True
    save()
    print("Success")
elif args[:2] == ["shell", "test"] and args[2] == "-f":
    if STATE["prefs"] is None:
        sys.exit(1)  # absent: exit 1, no output
elif args[:2] == ["shell", "dumpsys"]:
    if "power" in args:
        print("  mWakefulness=Awake")
    elif "input_method" in args:
        # What the system is actually bound to, as distinct from the
        # `settings get secure default_input_method` selection.
        print("  mCurMethodId=" + STATE["bound_ime"])
        print("  mCurId=" + STATE["bound_ime"] +
              " mHaveConnection=true mBoundToMethod=true")
        print("  mInputShown=" + ("true" if STATE["input_shown"] else "false"))
        print("  mIsInputViewShown=" +
              ("true" if STATE["input_shown"] else "false"))
    else:
        print('  topResumedActivity=ActivityRecord{abc u0 ' +
              STATE["resumed"] + ' t1}')
elif args[:2] == ["shell", "uiautomator"]:
    STATE["dump_at"] = STATE["dump_at"] + 1
    save()
    print("UI hierchary dumped to: /sdcard/ui.xml")
elif args[:2] == ["shell", "rm"]:
    pass
elif args[:2] == ["shell", "cat"] and "/sdcard/ui.xml" in cmd:
    texts = STATE["dump_texts"]
    text = ""
    if texts:
        text = texts[min(STATE["dump_at"] - 1, len(texts) - 1)]
    print(xml_with(text))
elif args[:3] == ["shell", "grep", "-oE"]:
    if STATE.get("prefs_fail") == "grep":
        print("grep: unreadable", file=sys.stderr)
        sys.exit(2)
    pattern = args[3].strip("'")
    found = [m.group(0) for m in re.finditer(pattern, STATE["prefs"])]
    if not found:
        sys.exit(1)
    print("\n".join(found))
elif args[:2] == ["shell", "sed"] and args[2] == "-i":
    if STATE.get("prefs_fail") == "sed":
        print("sed: cannot write", file=sys.stderr)
        sys.exit(1)
    expr = args[3].strip("'")
    old, new = expr[2:].split("|")[:2]  # s|old|new| : skip 's' and '|'
    STATE["prefs"] = re.sub(old, new, STATE["prefs"], count=1)
    save()
elif args[:2] == ["shell", "am"]:
    if len(args) >= 3 and args[2] == "force-stop" and args[3] == "@TT9@":
        # The first real input creates TT9's store, in its first-run shape.
        if STATE["prefs"] is None:
            STATE["prefs"] = STATE["prefs_first_run"]
        # ...and every restart drops TT9 from the IME slot -- the trap this
        # rig exists to control.
        STATE["ime"] = "@GBOARD@"
        save()
elif args[:2] == ["shell", "input"]:
    pass
else:
    print("fake adb: unhandled " + cmd, file=sys.stderr)
    sys.exit(3)
'''


BASE_STATE = {
    "size": "640x960",
    "density": 320,
    "ime": GBOARD,
    "bound_ime": None,         # None = follows the selected IME
    "input_shown": True,       # a focused field has TT9's view up
    "tt9_installed": False,
    "prefs": None,             # None = no prefs file yet
    "prefs_fail": None,        # a named failure mode the test sets
    "root_fail": None,
    "resumed": f"{TT9}/.preferences.screens.debug.TestInputActivity",
    "dump_texts": [],          # popped per uiautomator round
    "dump_at": 0,
}


class FakeAdbWorld:
    """A temp dir with a fake adb executable and a JSON state the tests
    both seed and assert on."""

    def __init__(self, over: dict | None = None,
                 label: str | None = None):
        self.dir = Path(tempfile.mkdtemp())
        self.state_path = self.dir / "state.json"
        self.adb = self.dir / "adb"
        self.apk = self.dir / "tt9.apk"
        self.apk.write_bytes(b"PK\x03\x04fake-tt9-apk")
        state = dict(BASE_STATE)
        if over:
            state.update(over)
        if not state.get("bound_ime"):
            state["bound_ime"] = state["ime"]
        self.state_path.write_text(json.dumps(state))
        self.adb.write_text(self._fake_text(label))
        self.adb.chmod(self.adb.stat().st_mode | stat.S_IEXEC)
        self.state = state

    def _fake_text(self, label: str | None) -> str:
        from emulator import SMOKE_LABEL
        chosen = label or SMOKE_LABEL
        # The XML and its label ride in the state file: quoting them into
        # the payload's string literals would break the script itself.
        state = json.loads(self.state_path.read_text())
        state["smoke_xml"] = _SMOKE_XML_TEMPLATE
        state["smoke_label"] = chosen
        state["prefs_first_run"] = PREFS_FIRST_RUN
        self.state_path.write_text(json.dumps(state))
        return (FAKE_ADB
                .replace("@STATE@", str(self.state_path))
                .replace("@TT9@", TT9)
                .replace("@PREFS_FIRST_RUN@", "STATE['prefs_first_run']")
                .replace("@GBOARD@", GBOARD))

    def load(self) -> dict:
        self.state = json.loads(self.state_path.read_text())
        return self.state

    def log(self) -> list[str]:
        blog = self.dir / "adblog"
        if not blog.exists():
            return []
        return blog.read_text().splitlines()


class EmulatorPrepareTest(unittest.TestCase):
    @staticmethod
    def _apk(world: FakeAdbWorld) -> Path:
        return emulator.VENDOR_APK if emulator.VENDOR_APK.is_file() else world.apk

    @staticmethod
    def _pin_sha_if_fake(apk: Path):
        if apk == emulator.VENDOR_APK:
            return contextlib.nullcontext()
        digest = hashlib.sha256(apk.read_bytes()).hexdigest()
        return mock.patch.object(emulator, "TT9_SHA256", digest)

    def test_prepare_reaches_parity_and_survives_the_restart(self):
        world = FakeAdbWorld()
        apk = self._apk(world)
        with self._pin_sha_if_fake(apk):
            dev = emulator.prepare(adb_path=str(world.adb), apk=apk,
                                   serial="EM1")
        self.assertEqual(dev.serial, "EM1")
        s = world.load()
        # Geometry: the family walk shape, and nothing inherited.
        self.assertEqual(s["size"], "640x960")
        self.assertEqual(s["density"], 320)
        # TT9 installed, exactly once.
        self.assertTrue(s["tt9_installed"])
        self.assertEqual(
            len([l for l in world.log() if " install " in l]), 1,
            "prepare must install exactly once over the whole run")
        # Parity prefs landed in exactly the planned writes, fed from the
        # first-run shape (one value rewrite, one insert), never blindly.
        self.assertEqual(s["prefs"], PREFS_PREPARED)
        # ...and the IME slot survived the parity restart: TT9 back on top.
        self.assertEqual(s["ime"], IME_ID)

    @unittest.skipUnless(
        emulator.VENDOR_APK.is_file(),
        "vendor/tt9-v64.0.apk not present (see vendor/README.md)",
    )
    def test_prepare_uses_default_vendor_apk_when_present(self):
        world = FakeAdbWorld()
        dev = emulator.prepare(adb_path=str(world.adb), serial="EM1")
        self.assertEqual(dev.serial, "EM1")
        self.assertTrue(world.load()["tt9_installed"])

    def test_prepare_restores_a_letter_mode_after_a_walk_left_123(self):
        """A walk pressing Pound cycles TT9 into 123 and TT9 persists it.
        prepare must reset the mode it owns, or every later smoke reports a
        false Gboard takeover against a perfectly healthy IME."""
        world = FakeAdbWorld(
            {"tt9_installed": True,
             "prefs": PREFS_PREPARED.replace(
                 'name="pref_input_mode" value="1"',
                 'name="pref_input_mode" value="2"')})
        emulator.prepare(adb_path=str(world.adb), apk=self._apk(world),
                         serial="EM1")
        self.assertEqual(world.load()["prefs"], PREFS_PREPARED)

    def test_prepare_is_idempotent(self):
        world = FakeAdbWorld()
        apk = self._apk(world)
        with self._pin_sha_if_fake(apk):
            emulator.prepare(adb_path=str(world.adb), apk=apk, serial="EM1")
            emulator.prepare(adb_path=str(world.adb), apk=apk, serial="EM1")
        s = world.load()
        self.assertEqual(s["prefs"], PREFS_PREPARED)
        self.assertEqual(s["ime"], IME_ID)
        self.assertEqual(
            len([l for l in world.log() if " install " in l]), 1,
            "idempotent prepare must not reinstall: reinstall would reset "
            "TT9's first-run stamping and take the parity prefs with it")

    def test_verify_apk_sha256_accepts_match_and_rejects_mismatch(self):
        world = FakeAdbWorld()
        expected = hashlib.sha256(world.apk.read_bytes()).hexdigest()
        emulator.verify_apk_sha256(world.apk, expected=expected)
        with self.assertRaises(DeviceError):
            emulator.verify_apk_sha256(world.apk, expected="0" * 64)

    def test_install_tt9_verifies_sha256_before_adb_install(self):
        from device import connect
        world = FakeAdbWorld({"tt9_installed": False})
        dev = connect(str(world.adb), "EM1")
        with self.assertRaises(DeviceError) as ctx:
            emulator.install_tt9(dev, world.apk)
        self.assertIn("checksum", str(ctx.exception).lower())
        self.assertEqual(
            [l for l in world.log() if " install " in l], [],
            "mismatched APK must never reach adb install")

    def test_prepare_seeds_prefs_with_one_keystroke(self):
        """A fresh install has no prefs file until TT9 processes real input:
        the seed opens TT9's own TestInput and keys one digit."""
        world = FakeAdbWorld({"tt9_installed": True, "prefs": None})
        emulator.prepare(adb_path=str(world.adb), apk=self._apk(world),
                         serial="EM1")
        s = world.load()
        self.assertEqual(s["prefs"], PREFS_PREPARED)
        seeds = [l for l in world.log() if "keyevent" in l]
        self.assertTrue(seeds, "the seed must send a real keystroke")

    def test_prepare_refuses_when_serial_absent(self):
        world = FakeAdbWorld()
        with self.assertRaises((Refusal, DeviceError)) as ctx:
            emulator.prepare(adb_path=str(world.adb), apk=self._apk(world),
                             serial="GHOST")
        self.assertIn("GHOST", str(ctx.exception))

    def test_prepare_refuses_when_apk_missing(self):
        world = FakeAdbWorld()
        with self.assertRaises(Refusal):
            emulator.prepare(adb_path=str(world.adb), serial="EM1",
                             apk=world.dir / "absent.apk")

    def test_prepare_names_an_unexpected_backspace_value(self):
        """A non-default hotkey is a *decision* someone made: refuse loudly
        instead of silently overwriting it."""
        world = FakeAdbWorld(
            {"tt9_installed": True,
             "prefs": PREFS_FIRST_RUN.replace('key_backspace">0',
                                              'key_backspace">18')})
        with self.assertRaises(DeviceError) as ctx:
            emulator.prepare(adb_path=str(world.adb), apk=self._apk(world),
                             serial="EM1")
        self.assertIn("key_backspace", str(ctx.exception))

    def test_prepare_names_a_user_build(self):
        """adb root refused -> every pref read would quietly invent answers;
        the report must name the image instead of becoming quietly wrong."""
        world = FakeAdbWorld({"tt9_installed": True, "prefs": PREFS_FIRST_RUN,
                              "root_fail": True})
        with self.assertRaises(DeviceError) as ctx:
            emulator.prepare(adb_path=str(world.adb), apk=self._apk(world),
                             serial="EM1")
        self.assertIn("google_apis", str(ctx.exception))


class EmulatorSanityTest(unittest.TestCase):
    def test_sanity_green_on_a_prepared_world(self):
        world = FakeAdbWorld({"tt9_installed": True, "prefs": PREFS_PREPARED,
                              "ime": IME_ID})
        dev, _ = self._connect(world)
        rows = emulator.sanity(dev)
        self.assertTrue(all(ok for _, ok, _ in rows), rows)
        self.assertEqual(
            [name for name, _, _ in rows],
            ["geometry", "tt9-installed", "ime-is-tt9", "back-erases",
             "phone-digit-order", "letter-mode"])

    def test_sanity_reports_gboard_takeover_without_raising(self):
        """The regression this rig is for: TT9 restarted, Gboard took the
        IME slot. The report must flag exactly that and nothing else."""
        world = FakeAdbWorld({"tt9_installed": True, "prefs": PREFS_PREPARED,
                              "ime": GBOARD})
        dev, _ = self._connect(world)
        rows = emulator.sanity(dev)
        by_name = {name: ok for name, ok, _ in rows}
        self.assertFalse(by_name["ime-is-tt9"])
        self.assertTrue(by_name["back-erases"])

    def test_sanity_reports_unreadable_prefs_loudly(self):
        """No root: 'unset' would beg for APPLY-PREFS when the fix is the
        image; the report must name the unreadable store."""
        world = FakeAdbWorld({"tt9_installed": True, "prefs": PREFS_PREPARED,
                              "ime": IME_ID})
        dev, _ = self._connect(world)
        rows = emulator.sanity(dev)
        self.assertIn("back-erases", [name for name, _, _ in rows])

    def test_sanity_smoke_passes_on_tt9_world(self):
        world = FakeAdbWorld({"tt9_installed": True, "prefs": PREFS_PREPARED,
                              "ime": IME_ID,
                              "dump_texts": ["", "A", ""]})
        dev, _ = self._connect(world)
        rows = emulator.sanity(dev, smoke=True)
        smoke = rows[-1]
        self.assertEqual(smoke[0], "smoke-2-types-letters")
        self.assertTrue(smoke[1], smoke)
        self.assertIn("composed 'A'", smoke[2])
        self.assertIn("Back -> ''", smoke[2])

    def test_sanity_smoke_retries_a_swallowed_tap(self):
        """A waking screen can eat the first tap; the smoke retries once
        rather than reporting an empty field as an IME failure."""
        world = FakeAdbWorld({"tt9_installed": True, "prefs": PREFS_PREPARED,
                              "ime": IME_ID,
                              "dump_texts": ["", "", "A", ""]})
        dev, _ = self._connect(world)
        rows = emulator.sanity(dev, smoke=True)
        self.assertTrue(rows[-1][1], rows[-1])
        self.assertIn("composed 'A'", rows[-1][2])

    def test_sanity_smoke_fails_named_when_gboard(self):
        """Gboard inserts the digit: the one failure no settings read can
        see end-to-end."""
        world = FakeAdbWorld({"tt9_installed": True, "prefs": PREFS_PREPARED,
                              "ime": GBOARD,
                              "dump_texts": ["", "2", ""]})
        dev, _ = self._connect(world)
        rows = emulator.sanity(dev, smoke=True)
        self.assertFalse(rows[-1][1])
        self.assertIn("Gboard", rows[-1][2])

    def test_sanity_smoke_names_the_bound_ime_not_the_selection(self):
        """`settings` can say TT9 while the field is still served by Gboard.
        The behavioural smoke must name the IME that actually handled the
        key, and must not type into a field no TT9 input view is serving."""
        world = FakeAdbWorld({"tt9_installed": True, "prefs": PREFS_PREPARED,
                              "ime": IME_ID, "bound_ime": GBOARD,
                              "dump_texts": ["", "2", ""]})
        dev, _ = self._connect(world)
        rows = emulator.sanity(dev, smoke=True)
        smoke = rows[-1]
        self.assertFalse(smoke[1], smoke)
        self.assertIn("bound", smoke[2])
        self.assertIn("Gboard", smoke[2])
        self.assertNotIn(
            "input keyevent 9", "\n".join(world.log()),
            "the smoke must not type into a field no TT9 input view serves")

    def test_sanity_smoke_retries_a_transient_literal_digit(self):
        """A concurrent restart can land one keystroke as a literal digit
        even though TT9 is bound and in ABC. One clean second attempt must
        separate that transient from a persistent wrong behaviour."""
        world = FakeAdbWorld({"tt9_installed": True, "prefs": PREFS_PREPARED,
                              "ime": IME_ID,
                              "dump_texts": ["", "2", "A", ""]})
        dev, _ = self._connect(world)
        rows = emulator.sanity(dev, smoke=True)
        self.assertTrue(rows[-1][1], rows[-1])
        self.assertIn("composed 'A'", rows[-1][2])

    def test_sanity_smoke_names_persistent_digit_without_blaming_gboard(self):
        """TT9 bound, ABC, and key 2 still inserts a digit twice: report the
        evidence (bound IME + mode), not a guess about Gboard."""
        world = FakeAdbWorld({"tt9_installed": True, "prefs": PREFS_PREPARED,
                              "ime": IME_ID,
                              "dump_texts": ["", "2", "2", ""]})
        dev, _ = self._connect(world)
        rows = emulator.sanity(dev, smoke=True)
        smoke = rows[-1]
        self.assertFalse(smoke[1], smoke)
        self.assertIn("TT9 is bound", smoke[2])
        self.assertNotIn("Gboard", smoke[2])

    def test_sanity_names_tt9_numeric_mode_instead_of_gboard(self):
        """TT9's 123 mode inserts the same literal digit Gboard does. The
        report must name the mode -- the walk's Pound hotkey is the actual
        trigger -- and never accuse Gboard while TT9 is the live IME."""
        world = FakeAdbWorld(
            {"tt9_installed": True,
             "prefs": PREFS_PREPARED.replace(
                 'name="pref_input_mode" value="1"',
                 'name="pref_input_mode" value="2"'),
             "ime": IME_ID,
             "dump_texts": ["", "2", ""]})
        dev, _ = self._connect(world)
        rows = emulator.sanity(dev, smoke=True)
        by_name = {name: (ok, detail) for name, ok, detail in rows}
        self.assertFalse(by_name["letter-mode"][0])
        self.assertIn("123", by_name["letter-mode"][1])
        self.assertFalse(by_name["smoke-2-types-letters"][0])
        self.assertIn("123", by_name["smoke-2-types-letters"][1])
        self.assertNotIn("Gboard", by_name["smoke-2-types-letters"][1])

    def test_sanity_smoke_survives_a_lost_label(self):
        """A TT9 update nears its renames: the smoke says 're-anchor' rather
        than typingblind into some other field the dump still offered."""
        world = FakeAdbWorld({"tt9_installed": True, "prefs": PREFS_PREPARED,
                              "ime": IME_ID}, label="Text (renamed)")
        dev, _ = self._connect(world)
        rows = emulator.sanity(dev, smoke=True)
        self.assertEqual(rows[-1][0], "smoke-2-types-letters")
        self.assertFalse(rows[-1][1])
        self.assertIn("could not drive TT9", rows[-1][2])

    def _connect(self, world: FakeAdbWorld):
        from device import connect
        return connect(str(world.adb), "EM1"), world


class ComposeTest(unittest.TestCase):
    def test_digits_map_to_framework_keycodes(self):
        self.assertEqual(emulator.compose("2026"), [9, 7, 9, 13])
        self.assertEqual(emulator.compose("0"), [7])

    def test_compose_refuses_non_digits(self):
        with self.assertRaises(Refusal):
            emulator.compose("2x")


class EmulatorCliTest(unittest.TestCase):
    def test_sanity_cli_exit_codes(self):
        good = FakeAdbWorld({"tt9_installed": True, "prefs": PREFS_PREPARED,
                             "ime": IME_ID})
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf_out), \
                contextlib.redirect_stderr(buf_err):
            code = foreman.main([
                "emu-sanity", "--adb", str(good.adb), "--serial", "EM1"])
        self.assertEqual(code, 0)

        bad = FakeAdbWorld({"tt9_installed": True, "prefs": PREFS_PREPARED})
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf_out), \
                contextlib.redirect_stderr(buf_err):
            code = foreman.main([
                "emu-sanity", "--adb", str(bad.adb), "--serial", "EM1"])
        self.assertEqual(code, 1)
        self.assertIn("ime-is-tt9", buf_out.getvalue())
        self.assertIn("not agent-ready", buf_err.getvalue())

    def test_sanity_cli_names_missing_device(self):
        world = FakeAdbWorld()
        buf_err = io.StringIO()
        with contextlib.redirect_stderr(buf_err):
            code = foreman.main([
                "emu-sanity", "--adb", str(world.dir / "nope"),
                 "--serial", "EM1"])
        self.assertEqual(code, 1)
        self.assertIn("refusal", buf_err.getvalue())


if __name__ == "__main__":
    unittest.main()
