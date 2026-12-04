"""The absent/unparseable distinction. Ported from sweep/state.py."""
import json
import tempfile
import unittest
from pathlib import Path

import appstate


class ReadJsonTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "thing.json"

    def test_absent_returns_the_default(self):
        self.assertEqual(appstate.read_json(self.path, {"a": 1}), {"a": 1})
        self.assertEqual(appstate.read_json(self.dir / "nope.json", []), [])

    def test_valid_json_is_returned(self):
        self.path.write_text('{"k": [1, 2]}', encoding="utf-8")
        self.assertEqual(appstate.read_json(self.path, {}), {"k": [1, 2]})

    def test_unparseable_raises_naming_the_file(self):
        self.path.write_text('{"k": ', encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            appstate.read_json(self.path, {})
        self.assertIn("thing.json", str(ctx.exception))

    def test_wrong_container_raises(self):
        self.path.write_text('{"k": 1}', encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            appstate.read_json(self.path, [], want=list)
        self.assertIn("thing.json", str(ctx.exception))

    def test_a_truncated_file_never_reads_as_empty(self):
        self.path.write_text('[{"kind": "dismiss"}', encoding="utf-8")
        with self.assertRaises(ValueError):
            appstate.read_json(self.path, [])


class WriteJsonTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "thing.json"

    def test_round_trips(self):
        appstate.write_json(self.path, {"a": [1, 2]})
        self.assertEqual(json.loads(self.path.read_text()), {"a": [1, 2]})

    def test_replaces_the_whole_file(self):
        self.path.write_text('{"old": true, "gone": 1}', encoding="utf-8")
        appstate.write_json(self.path, {"new": 1})
        self.assertEqual(json.loads(self.path.read_text()), {"new": 1})

    def test_leaves_no_temp_files_behind(self):
        appstate.write_json(self.path, {"a": 1})
        leftovers = [p.name for p in self.dir.iterdir() if p.name != "thing.json"]
        self.assertEqual(leftovers, [])

    def test_write_is_visible_after_a_read(self):
        appstate.write_json(self.path, {"a": 1})
        self.assertEqual(appstate.read_json(self.path, {}), {"a": 1})
