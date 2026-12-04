import dataclasses
import tempfile
import unittest
from pathlib import Path

import batch as batch_mod
from batch import Batch, Entry, list_batches, load, new_batch, save

PROOF = {
    "task_id": "t1", "repo": "Clock",
    "red": {"command": "c", "exit_code": 1, "test_count": 8, "failures": 2},
    "green": {"command": "c", "exit_code": 0, "test_count": 8, "failures": 0},
    "mutation": {"count": 1, "landed": True},
    "files_changed": ["A.kt"], "tests_added": 0, "tests_removed": 2,
    "out_of_scope": [], "commit": "abc1234", "clean_tree": True, "attempts": 1,
}


class BatchTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._real = batch_mod.BATCH_DIR
        batch_mod.BATCH_DIR = self.dir

    def tearDown(self):
        batch_mod.BATCH_DIR = self._real

    def test_a_new_batch_starts_all_queued(self):
        b = new_batch("Clock", ["t1", "t2"], "2026-10-01T10:00:00Z")
        self.assertEqual([e.status for e in b.entries], ["queued", "queued"])
        self.assertEqual(b.repo, "Clock")
        self.assertEqual(b.gate, None)

    def test_an_old_record_maps_pending_to_queued(self):
        """Records written before the session work say `pending`; they must
        load, not resurrect the old vocabulary in the new UI."""
        b = new_batch("Clock", ["t1"], "2026-10-01T10:00:00Z")
        raw = {"id": b.id, "repo": b.repo, "started": b.started, "gate": None,
               "entries": [{"task_id": "t1", "repo": "Clock", "status": "pending",
                            "note": "", "proof": None}]}
        batch_mod.appstate.write_json(batch_mod._path(b.id), raw)
        self.assertEqual(load(b.id).entries[0].status, "queued")

    def test_an_entry_carries_its_session_question_and_cost(self):
        b = new_batch("Clock", ["t1"], "2026-10-01T10:00:00Z")
        e = Entry(task_id="t1", repo="Clock", status="parked", note="",
                  proof=None, session_id="ses_1",
                  question={"title": "Which?", "fields": []}, cost=0.5)
        save(dataclasses.replace(b, entries=(e,)))
        got = load(b.id).entries[0]
        self.assertEqual(got.session_id, "ses_1")
        self.assertEqual(got.question["title"], "Which?")
        self.assertEqual(got.cost, 0.5)

    def test_round_trips_through_disk(self):
        b = new_batch("Clock", ["t1"], "2026-10-01T10:00:00Z")
        save(b)
        self.assertEqual(load(b.id), b)

    def test_the_record_is_on_disk_not_in_memory(self):
        """A batch takes minutes and serve may restart mid-run. A record held
        only in memory would orphan every running fix."""
        b = new_batch("Clock", ["t1"], "2026-10-01T10:00:00Z")
        save(b)
        self.assertTrue((self.dir / f"{b.id}.json").is_file())
        self.assertIn(b.id, list_batches())

    def test_an_entry_carries_its_proof_and_its_signals(self):
        b = new_batch("Clock", ["t1"], "2026-10-01T10:00:00Z")
        e = Entry(task_id="t1", repo="Clock", status="done", note="", proof=PROOF)
        save(dataclasses.replace(b, entries=(e,)))
        got = load(b.id)
        self.assertEqual(got.entries[0].status, "done")
        self.assertTrue(any(s.level == "warn" for s in got.entries[0].risk()))

    def test_an_entry_with_no_proof_has_no_signals(self):
        e = Entry(task_id="t1", repo="Clock", status="failed", note="boom", proof=None)
        self.assertEqual(e.risk(), ())

    def test_a_gate_result_survives_the_round_trip(self):
        b = new_batch("Clock", ["t1"], "2026-10-01T10:00:00Z")
        save(dataclasses.replace(b, gate={"passed": True, "reason": "both",
                                          "runs": [{"command": "./gradlew", "exit_code": 0}]}))
        self.assertTrue(load(b.id).gate["passed"])

    def test_an_unknown_batch_raises_naming_the_file(self):
        with self.assertRaises(ValueError) as ctx:
            load("nope")
        self.assertIn("nope", str(ctx.exception))

    def test_a_missing_directory_lists_empty(self):
        batch_mod.BATCH_DIR = self.dir / "absent"
        self.assertEqual(list_batches(), [])

    def test_batches_are_listed_by_recency_of_name(self):
        from datetime import datetime, timezone
        for i in range(3):
            save(new_batch("Clock", [f"t{i}"], f"2026-10-01T10:0{i}:00Z"))
        self.assertEqual(len(list_batches()), 3)
        self.assertEqual(list_batches(), sorted(list_batches()))
