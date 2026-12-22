import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pruning


class PruningTest(unittest.TestCase):
    def test_prunes_old_terminal_records_and_runs_while_keeping_active_and_recent(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
            old_ts = (now - timedelta(days=30)).timestamp()
            recent_ts = (now - timedelta(days=2)).timestamp()

            landings = root / "landings"
            landings.mkdir()
            # Protected metadata file
            meta = landings / "_resets.json"
            meta.write_text("{}", encoding="utf-8")
            os.utime(meta, (old_ts, old_ts))

            # Old active record must NOT be pruned
            active = landings / "Clock-active.json"
            active.write_text(json.dumps({"status": "running"}), encoding="utf-8")
            os.utime(active, (old_ts, old_ts))

            # 4 old done records + 1 recent done record
            for i in range(4):
                p = landings / f"Clock-old-{i}.json"
                p.write_text(json.dumps({"status": "passed"}), encoding="utf-8")
                os.utime(p, (old_ts + i, old_ts + i))
            recent = landings / "Clock-recent.json"
            recent.write_text(json.dumps({"status": "passed"}), encoding="utf-8")
            os.utime(recent, (recent_ts, recent_ts))

            # Old run bundles
            runs = root / "runs"
            runs.mkdir()
            for i in range(3):
                b = runs / f"bundle-{i}"
                b.mkdir()
                (b / "meta.json").write_text("{}", encoding="utf-8")
                os.utime(b, (old_ts + i, old_ts + i))

            rep = pruning.prune_artifacts(
                root, max_age_days=14, keep_latest=2, keep_runs=1, now=now,
            )
            self.assertTrue(meta.exists())
            self.assertTrue(active.exists())
            self.assertTrue(recent.exists())
            self.assertEqual(rep.removed_files, 3)
            self.assertEqual(rep.removed_dirs, 2)
            self.assertGreater(rep.bytes_freed, 0)
            self.assertEqual(len(list(runs.iterdir())), 1)

    def test_is_active_json_detects_active_batch_entries(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            active_batch = root / "batch-active.json"
            active_batch.write_text(
                json.dumps({"entries": [{"status": "running"}]}),
                encoding="utf-8",
            )
            self.assertTrue(pruning._is_active_json(active_batch))

            mixed_batch = root / "batch-mixed.json"
            mixed_batch.write_text(
                json.dumps({"entries": [{"status": "done"}, {"status": "parked"}]}),
                encoding="utf-8",
            )
            self.assertTrue(pruning._is_active_json(mixed_batch))

            done_batch = root / "batch-done.json"
            done_batch.write_text(
                json.dumps({"entries": [{"status": "done"}]}),
                encoding="utf-8",
            )
            self.assertFalse(pruning._is_active_json(done_batch))


if __name__ == "__main__":
    unittest.main()
