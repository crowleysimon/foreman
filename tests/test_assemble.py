import json
import sys
import tempfile
import unittest
from io import StringIO
from pathlib import Path

import harness
from bundle import read_bundle
from foreman import main


def _run_main(args):
    """Run main() with stdout/stderr suppressed."""
    old_out, old_err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = StringIO(), StringIO()
    try:
        return main(args)
    finally:
        sys.stdout, sys.stderr = old_out, old_err


class AssembleTest(unittest.TestCase):
    def setUp(self):
        self.src = Path(tempfile.mkdtemp())
        self.out = Path(tempfile.mkdtemp()) / "run-1"
        self.keymap = Path(tempfile.mkdtemp()) / "keymap.json"
        self.keymap.write_text(json.dumps({"DPAD_CENTER": "0x1c"}))

        # Set up raw artifacts
        shots_dir = self.src / "shots"
        shots_dir.mkdir()
        (shots_dir / "0001-home.png").write_bytes(harness.PNG_1PX)
        (shots_dir / "0002-nowplaying.png").write_bytes(harness.PNG_1PX)
        (self.src / "logcat.txt").write_text("--------- beginning of main\n")
        (self.src / "keys.raw").write_text(
            "[  1.0] /dev/input/event2: 0001 001c 00000001\n"
            "[  1.1] /dev/input/event2: 0001 001c 00000000\n"
        )

    def test_happy_path(self):
        ret = _run_main([
            "assemble", str(self.src), str(self.out),
            "--app", "podcasts",
            "--build-sha", "abc123",
            "--device", "emulator-5554",
            "--started", "2026-09-30T10:00:00Z",
            "--duration", "60",
            "--keymap", str(self.keymap),
        ])
        self.assertEqual(ret, 0)
        b = read_bundle(self.out)
        self.assertEqual(b.meta.app, "podcasts")
        self.assertEqual(len(b.shots), 2)
        self.assertEqual(b.shots[0].route, "Home")
        self.assertEqual(len(b.keys), 1)

    def test_missing_shots_dir_is_an_error(self):
        import shutil
        shutil.rmtree(self.src / "shots")
        ret = _run_main([
            "assemble", str(self.src), str(self.out),
            "--app", "podcasts",
            "--build-sha", "abc123",
            "--device", "emulator-5554",
            "--started", "2026-09-30T10:00:00Z",
            "--duration", "60",
            "--keymap", str(self.keymap),
        ])
        self.assertNotEqual(ret, 0)


if __name__ == "__main__":
    unittest.main()