import json, tempfile, unittest
from pathlib import Path
import appstate, summaries

class SummariesTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._s, self._a = summaries.SUMMARIES_DIR, summaries.ANNOTATIONS_PATH
        summaries.SUMMARIES_DIR = self.dir / "summaries"
        summaries.ANNOTATIONS_PATH = self.dir / "annotations.json"
        self._root = appstate.FOREMAN_ROOT
        appstate.FOREMAN_ROOT = self.dir
    def tearDown(self):
        summaries.SUMMARIES_DIR, summaries.ANNOTATIONS_PATH = self._s, self._a
        appstate.FOREMAN_ROOT = self._root

    def test_key_is_repo_and_first_ten_of_the_diff_hash(self):
        h = summaries.diff_sha("diff text")
        self.assertEqual(summaries.key_for("rss", h), "rss-" + h[:10])

    def test_round_trip_and_freshen(self):
        s = summaries.Summary(repo="rss", shas=["507e733"], diff_sha256="ab"*32,
                              status="generating", text=None, provenance={"gate": "unknown", "source": "", "notes": []},
                              meta={"model": "deepseek-flash"}, error=None,
                              started_at="2026-10-05T00:00:00Z")
        summaries.save(s)
        got = summaries.load(summaries.key_for("rss", s.diff_sha256))
        self.assertEqual(got.shas, ["507e733"])
        # older than the window -> failed
        stale = summaries.freshen(got, now="2026-10-05T01:00:00Z")
        self.assertEqual(stale.status, "failed")
        self.assertIn("interrupted", stale.error)

    def test_api_key_prefers_env_then_secrets(self):
        import os
        prior = os.environ.pop("DEEPSEEK_API_KEY", None)
        try:
            self.assertEqual(summaries.api_key(), "")          # nothing yet
            summaries.ANNOTATIONS_PATH.parent.joinpath("secrets.json").write_text(
                json.dumps({"deepseek_api_key": "k1"}))
            self.assertEqual(summaries.api_key(), "k1")
            os.environ["DEEPSEEK_API_KEY"] = "k2"
            try:
                self.assertEqual(summaries.api_key(), "k2")
            finally:
                del os.environ["DEEPSEEK_API_KEY"]
        finally:
            if prior is not None:
                os.environ["DEEPSEEK_API_KEY"] = prior

    def test_prompt_includes_provenance_subjects_and_truncation_marker(self):
        system, user = summaries.build_prompt(
            app="rss", subjects=["fix(rss): rss:s1-key-repeat"],
            tasks=["rss:s1-key-repeat: held keys fired twice"],
            provenance={"gate": "unknown", "source": "static",
                        "notes": ["run tainted by double-start"]},
            diff="+ x\n- y", truncated=True)
        self.assertIn("rss:s1-key-repeat", user)
        self.assertIn("double-start", user)
        self.assertIn("truncated", user.lower())
        self.assertIn("JSON", system)

    def test_parse_reply_tolerates_fences_and_falls_back_to_raw(self):
        ok = '```json\n{"what": "does a thing", "check": ["a", "b"]}\n```'
        self.assertEqual(summaries.parse_reply(ok),
                         {"what": "does a thing", "check": ["a", "b"]})
        self.assertEqual(summaries.parse_reply("plain words"),
                         {"what": "plain words", "check": []})

    def test_generate_uses_the_injected_transport_and_records_meta(self):
        calls = []
        def fake(system, user, model, key):
            calls.append((model, key))
            return '{"what": "w", "check": ["c"]}'
        s = summaries.generate("rss", "+ a\n- b", shas=["507e733"],
                               subjects=["fix"], tasks=["t"],
                               provenance={"gate": "unknown", "source": "static", "notes": []},
                               transport=fake, key="k", model="deepseek-flash")
        self.assertEqual(s.status, "ready")
        self.assertEqual(s.text, {"what": "w", "check": ["c"]})
        self.assertFalse(s.meta["truncated"])
        self.assertEqual(calls, [("deepseek-flash", "k")])

    def test_generate_marks_a_transport_error_failed(self):
        def dead(*a, **k):
            raise OSError("boom")
        s = summaries.generate("rss", "d", shas=["s"], subjects=[], tasks=[],
                               provenance={}, transport=dead, key="k")
        self.assertEqual(s.status, "failed")
        self.assertIn("boom", s.error)

    def test_provenance_reads_annotations_and_gate_facts(self):
        summaries.ANNOTATIONS_PATH.write_text(json.dumps(
            {"rss:507e733": "run tainted by the double-start defect"}))
        prov = summaries.provenance_for("rss", ["507e733"],
                                        gate={"passed": True, "reason": "both invocations green"},
                                        source="static")
        self.assertEqual(prov["gate"], "passed")
        self.assertEqual(prov["source"], "static")
        self.assertIn("double-start", prov["notes"][0])

    def test_load_tolerates_unknown_keys_while_rejecting_missing_required_fields(self):
        summaries.SUMMARIES_DIR.mkdir(parents=True, exist_ok=True)
        key = "rss-0123456789"
        payload = {
            "repo": "rss",
            "shas": ["507e733"],
            "diff_sha256": "0123456789" + "0" * 54,
            "status": "ready",
            "text": {"what": "did a thing", "check": []},
            "provenance": {"gate": "passed", "source": "static", "notes": []},
            "meta": {"model": "deepseek-flash"},
            "error": None,
            "started_at": "2026-10-05T00:00:00Z",
            "schema_version": 2,
            "extra_metadata": {"foo": "bar"},
        }
        (summaries.SUMMARIES_DIR / f"{key}.json").write_text(json.dumps(payload), encoding="utf-8")
        got = summaries.load(key)
        self.assertIsNotNone(got)
        self.assertEqual(got.repo, "rss")
        self.assertEqual(got.status, "ready")

        bad_key = "rss-missing"
        (summaries.SUMMARIES_DIR / f"{bad_key}.json").write_text(
            json.dumps({"repo": "rss", "extra": 1}), encoding="utf-8"
        )
        with self.assertRaises(ValueError):
            summaries.load(bad_key)
