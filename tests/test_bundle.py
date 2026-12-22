import json
import tempfile
import unittest
from pathlib import Path

import harness
import bundle
from bundle import (
    SCHEMA,
    BundleError,
    KeyEvent,
    Shot,
    read_bundle,
    shot_id,
    write_bundle,
)


class WriteReadRoundTripTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()) / "run-001"

    def test_round_trips(self):
        harness.build_sample(self.root)
        b = read_bundle(self.root)
        self.assertEqual(b.meta.app, "podcasts")
        self.assertEqual(b.meta.source, "human")
        self.assertEqual(b.meta.schema, SCHEMA)
        self.assertEqual([s.index for s in b.shots], [1, 2, 3])
        self.assertEqual(b.shots[1].route, "NowPlaying")
        self.assertEqual(len(b.keys), 3)
        self.assertEqual(b.keys[2].repeatCount, 1)
        self.assertEqual(b.routes, ("Home", "NowPlaying", "Search", "Settings", "Stats"))
        self.assertTrue(b.logcat.is_file())

    def test_every_shot_file_exists_and_is_non_empty(self):
        harness.build_sample(self.root)
        b = read_bundle(self.root)
        for s in b.shots:
            p = b.root / "shots" / s.name
            self.assertTrue(p.is_file(), p)
            self.assertGreater(p.stat().st_size, 0, p)

    def test_shot_id_is_stable_and_zero_padded(self):
        harness.build_sample(self.root)
        b = read_bundle(self.root)
        self.assertEqual(shot_id("run-001", b.shots[0]), "run-001:0001")
        self.assertEqual(shot_id("run-001", b.shots[2]), "run-001:0003")


class CaptureOrderTest(unittest.TestCase):
    """Review Focus 5: non-padded names must not reorder the contact sheet."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()) / "run-001"

    def test_zero_padded_names_sort_correctly(self):
        write_bundle(
            self.root,
            harness.sample_meta(),
            shots=[
                ("0001-a.png", harness.PNG_1PX, "Home"),
                ("0002-b.png", harness.PNG_1PX, "Search"),
                ("0010-c.png", harness.PNG_1PX, "Stats"),
            ],
            keys=[],
            routes=["Home", "Search", "Stats"],
            logcat=b"x\n",
        )
        b = read_bundle(self.root)
        self.assertEqual([s.index for s in b.shots], [1, 2, 10])
        self.assertEqual([s.name for s in b.shots],
                         ["0001-a.png", "0002-b.png", "0010-c.png"])

    def test_names_without_padding_are_ordered_by_the_leading_number(self):
        write_bundle(
            self.root,
            harness.sample_meta(),
            shots=[
                ("1-a.png", harness.PNG_1PX, "Home"),
                ("10-c.png", harness.PNG_1PX, "Stats"),
                ("2-b.png", harness.PNG_1PX, "Search"),
            ],
            keys=[],
            routes=["Home", "Search", "Stats"],
            logcat=b"x\n",
        )
        b = read_bundle(self.root)
        self.assertEqual([s.index for s in b.shots], [1, 2, 10])
        self.assertEqual([s.route for s in b.shots], ["Home", "Search", "Stats"])


class RejectionTest(unittest.TestCase):
    """Review Focus 2: a present-but-broken artifact names the record."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()) / "run-001"

    def test_unknown_source_is_rejected(self):
        harness.build_sample(self.root, source="robot")
        with self.assertRaises(BundleError) as ctx:
            read_bundle(self.root)
        self.assertIn("source", str(ctx.exception))

    def test_wrong_schema_is_rejected(self):
        harness.build_sample(self.root, schema=2)
        with self.assertRaises(BundleError) as ctx:
            read_bundle(self.root)
        self.assertIn("schema", str(ctx.exception))

    def test_missing_shot_file_names_the_shot(self):
        harness.build_sample(self.root)
        (self.root / "shots" / "0002-nowplaying.png").unlink()
        with self.assertRaises(BundleError) as ctx:
            read_bundle(self.root)
        self.assertIn("0002-nowplaying.png", str(ctx.exception))

    def test_empty_shot_file_is_rejected(self):
        harness.build_sample(self.root)
        (self.root / "shots" / "0001-home.png").write_bytes(b"")
        with self.assertRaises(BundleError) as ctx:
            read_bundle(self.root)
        self.assertIn("0001-home.png", str(ctx.exception))

    def test_key_route_absent_from_route_map_names_the_record(self):
        harness.build_sample(self.root)
        keys_path = self.root / "keys.ndjson"
        lines = keys_path.read_text().splitlines()
        lines[1] = json.dumps(
            {"t": 0.9, "keyCode": 23, "repeatCount": 0, "route": "NoSuchRoute"}
        )
        keys_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with self.assertRaises(BundleError) as ctx:
            read_bundle(self.root)
        self.assertIn("NoSuchRoute", str(ctx.exception))
        self.assertIn("line 2", str(ctx.exception))

    def test_truncated_keys_file_is_not_read_as_empty(self):
        harness.build_sample(self.root)
        (self.root / "keys.ndjson").write_text('{"t": 0.5,', encoding="utf-8")
        with self.assertRaises(BundleError):
            read_bundle(self.root)

    def test_unparseable_meta_is_rejected(self):
        harness.build_sample(self.root)
        (self.root / "meta.json").write_text('{"app": ', encoding="utf-8")
        with self.assertRaises(BundleError):
            read_bundle(self.root)

    def test_decreasing_key_timestamps_are_rejected(self):
        write_bundle(
            self.root,
            harness.sample_meta(),
            shots=[("0001-a.png", harness.PNG_1PX, "Home")],
            keys=[
                {"t": 2.0, "keyCode": 20, "repeatCount": 0, "route": "Home"},
                {"t": 1.0, "keyCode": 20, "repeatCount": 0, "route": "Home"},
            ],
            routes=["Home"],
            logcat=b"x\n",
        )
        with self.assertRaises(BundleError) as ctx:
            read_bundle(self.root)
        self.assertIn("decrease", str(ctx.exception))


class NotesTest(unittest.TestCase):
    """A probe's per-shot observations ride the bundle, not a side channel.

    The note is part of the load-bearing interface: whatever a probe saw in a
    state must travel with that shot into Review, and a reader that gets no
    notes must get exactly "nothing was observed", never a crash.
    """

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()) / "run-001"

    def test_notes_round_trip(self):
        write_bundle(
            self.root,
            harness.sample_meta(source="probe"),
            shots=[("0001-home.png", harness.PNG_1PX, "Probe"),
                   ("0002-search.png", harness.PNG_1PX, "Probe")],
            keys=[],
            routes=["Probe"],
            logcat=b"x\n",
            notes={"0001-home.png": "the keypad focus ring is invisible",
                   "0002-search.png": "typing pauses playback"},
        )
        b = read_bundle(self.root)
        self.assertEqual(b.notes, {
            "0001-home.png": "the keypad focus ring is invisible",
            "0002-search.png": "typing pauses playback",
        })

    def test_a_note_for_an_unknown_shot_raises(self):
        with self.assertRaises(ValueError) as ctx:
            write_bundle(
                self.root,
                harness.sample_meta(source="probe"),
                shots=[("0001-home.png", harness.PNG_1PX, "Probe")],
                keys=[],
                routes=["Probe"],
                logcat=b"x\n",
                notes={"9999-nope.png": "a note for a shot that does not exist"},
            )
        self.assertIn("9999-nope.png", str(ctx.exception))

    def test_absent_notes_read_as_empty_and_write_no_file(self):
        harness.build_sample(self.root)
        self.assertEqual(read_bundle(self.root).notes, {})
        self.assertFalse((self.root / "notes.json").exists(),
                         "a bundle without observations carries no notes.json")

    def test_malformed_notes_names_the_file(self):
        harness.build_sample(self.root)
        (self.root / "notes.json").write_text("[]", encoding="utf-8")
        with self.assertRaises(BundleError) as ctx:
            read_bundle(self.root)
        self.assertIn("notes.json", str(ctx.exception))

    def test_a_non_string_note_is_refused_on_write(self):
        with self.assertRaises(ValueError) as ctx:
            write_bundle(
                self.root,
                harness.sample_meta(source="probe"),
                shots=[("0001-home.png", harness.PNG_1PX, "Probe")],
                keys=[],
                routes=["Probe"],
                logcat=b"x\n",
                notes={"0001-home.png": 7},
            )
        self.assertIn("0001-home.png", str(ctx.exception))
        self.assertIn("string", str(ctx.exception))

    def test_a_non_string_note_is_refused_on_read_naming_notes_json(self):
        write_bundle(
            self.root,
            harness.sample_meta(source="probe"),
            shots=[("0001-home.png", harness.PNG_1PX, "Probe")],
            keys=[],
            routes=["Probe"],
            logcat=b"x\n",
            notes={"0001-home.png": "a real observation"},
        )
        (self.root / "notes.json").write_text(
            json.dumps({"0001-home.png": 7}), encoding="utf-8")
        with self.assertRaises(BundleError) as ctx:
            read_bundle(self.root)
        self.assertIn("notes.json", str(ctx.exception))
        self.assertIn("string", str(ctx.exception))


class MetaModesFieldTest(unittest.TestCase):
    """The modes field: a bundle records which UI modes it captured."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()) / "run-001"

    def test_modes_round_trip(self):
        write_bundle(
            self.root,
            {**harness.sample_meta(), "modes": ["light", "dark"]},
            shots=[("0001-home.png", harness.PNG_1PX, "Home")],
            keys=[],
            routes=["Home"],
            logcat=b"x\n",
        )
        b = read_bundle(self.root)
        self.assertEqual(b.meta.modes, ("light", "dark"))

    def test_absent_modes_defaults_to_empty(self):
        harness.build_sample(self.root)
        b = read_bundle(self.root)
        self.assertEqual(b.meta.modes, ())


class MetaFieldTypeTest(unittest.TestCase):
    """Finding: int()/float() on garbage must name the file and field."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()) / "run-001"

    def test_non_integer_schema_names_the_field(self):
        harness.build_sample(self.root)
        import json
        meta_path = self.root / "meta.json"
        raw = json.loads(meta_path.read_text())
        raw["schema"] = "one"
        meta_path.write_text(json.dumps(raw))
        with self.assertRaises(BundleError) as ctx:
            read_bundle(self.root)
        self.assertIn("schema", str(ctx.exception))
        self.assertIn("meta.json", str(ctx.exception))

    def test_non_numeric_duration_names_the_field(self):
        harness.build_sample(self.root)
        import json
        meta_path = self.root / "meta.json"
        raw = json.loads(meta_path.read_text())
        raw["duration_s"] = "long"
        meta_path.write_text(json.dumps(raw))
        with self.assertRaises(BundleError) as ctx:
            read_bundle(self.root)
        self.assertIn("duration_s", str(ctx.exception))
        self.assertIn("meta.json", str(ctx.exception))


class DuplicateIndexTest(unittest.TestCase):
    """Finding 4: duplicate indices cause shot_id collision."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()) / "run-001"

    def test_duplicate_index_is_rejected(self):
        write_bundle(
            self.root,
            harness.sample_meta(),
            shots=[
                ("0001-home.png", harness.PNG_1PX, "Home"),
                ("0001-alt.png", harness.PNG_1PX, "Home"),
                ("0002-nowplaying.png", harness.PNG_1PX, "NowPlaying"),
            ],
            keys=[],
            routes=["Home", "NowPlaying"],
            logcat=b"x\n",
        )
        with self.assertRaises(BundleError) as ctx:
            read_bundle(self.root)
        self.assertIn("0001", str(ctx.exception))
        self.assertIn("0001-home.png", str(ctx.exception))
        self.assertIn("0001-alt.png", str(ctx.exception))


class IndistinguishableSourcesTest(unittest.TestCase):
    """Global constraint 5: human and roamer bundles parse identically."""

    def test_the_only_difference_is_the_source_field(self):
        human = Path(tempfile.mkdtemp()) / "run-h"
        rover = Path(tempfile.mkdtemp()) / "run-r"
        harness.build_sample(human, source="human")
        harness.build_sample(rover, source="roamer")
        a, b = read_bundle(human), read_bundle(rover)
        self.assertEqual(a.shots, b.shots)
        self.assertEqual(a.keys, b.keys)
        self.assertEqual(a.routes, b.routes)
        self.assertEqual(a.meta.app, b.meta.app)
        self.assertNotEqual(a.meta.source, b.meta.source)


class MetaOnlyReadTest(unittest.TestCase):
    """Latest-bundle selection needs only meta.json, not every screenshot."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()) / "run-001"

    def test_read_bundle_meta_matches_full_read_without_other_artifacts(self):
        harness.build_sample(self.root, app="podcasts")
        expected = read_bundle(self.root).meta
        (self.root / "shots").rename(self.root / "moved-shots")
        (self.root / "route-map.json").unlink()
        (self.root / "logcat.txt").unlink()
        self.assertEqual(bundle.read_bundle_meta(self.root), expected)

    def test_read_bundle_meta_rejects_missing_and_invalid_meta(self):
        with self.assertRaises(BundleError) as ctx:
            bundle.read_bundle_meta(self.root)
        self.assertIn("meta.json", str(ctx.exception))
        harness.build_sample(self.root, schema=2)
        with self.assertRaises(BundleError) as ctx:
            bundle.read_bundle_meta(self.root)
        self.assertIn("schema", str(ctx.exception))


class ContractTest(unittest.TestCase):
    def test_the_key_route_semantic_is_recorded_in_the_contract(self):
        """Two producers write keys.ndjson's `route` with different
        semantics -- the roamer attributes each key to the screen reached
        after the press, a getevent capture attributes every key to the most
        recent screenshot -- and a bundle reader cannot tell which semantic
        a field carries. That is the one thing the run-bundle contract
        forbids, so the contract must record both readings where every
        reader meets them."""
        doc = bundle.__doc__
        self.assertIn("after the press", doc)
        self.assertIn("most recent screenshot", doc)
