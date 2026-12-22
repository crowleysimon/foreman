"""Token and cost telemetry: one upserted record per session, plus rollups.

The point of the store is attribution, not billing, so the tests care about
three things: repeated observations do not double-count, the cumulative
fields survive the round trip, and the report can group and window them.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pricing
import registry
import usage
from harness import LiveServerTestCase

UTC = timezone.utc


def session(sid="ses_1", *, cost=0.25, created=None, idle=None,
            outcome="succeeded", model=None):
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    created = now_ms - 5000 if created is None else created
    idle = now_ms if idle is None else idle
    return {
        "id": sid,
        "cost": cost,
        "tokens": {"input": 1000, "output": 100, "reasoning": 20,
                   "cache": {"read": 400, "write": 10}},
        "time": {"created": created, "updated": idle, "idle": idle},
        "model": model or {"id": "deepseek-flash", "providerID": "deepseek",
                           "variant": "default"},
        "outcome": outcome,
        "title": "foreman: test",
    }


class UsageStoreTest(unittest.TestCase):
    def setUp(self):
        self._old = usage.USAGE_DIR
        self._tmp = tempfile.TemporaryDirectory()
        usage.USAGE_DIR = Path(self._tmp.name)

    def tearDown(self):
        usage.USAGE_DIR = self._old
        self._tmp.cleanup()

    def test_a_session_snapshot_is_stored_and_attributed(self):
        rec = usage.record(
            session(), role="dispatch", repo="podcasts", task_id="t1",
            model_tier="free", extra={"entry_status": "succeeded"})

        self.assertIsNotNone(rec)
        got = usage.load("ses_1")
        self.assertEqual(got.role, "dispatch")
        self.assertEqual(got.repo, "podcasts")
        self.assertEqual(got.task_id, "t1")
        self.assertEqual(got.model, "deepseek/deepseek-flash#default")
        self.assertEqual(got.model_tier, "free")
        self.assertAlmostEqual(got.cost_usd, 0.25)
        self.assertEqual(got.input_tokens, 1000)
        self.assertEqual(got.output_tokens, 100)
        self.assertEqual(got.reasoning_tokens, 20)
        self.assertEqual(got.cache_read_tokens, 400)
        self.assertEqual(got.cache_write_tokens, 10)
        self.assertEqual(got.outcome, "succeeded")
        self.assertEqual(got.duration_ms, 5000)
        self.assertEqual(got.extra, {"entry_status": "succeeded"})

    def test_the_same_session_polled_twice_counts_once(self):
        usage.record(session(cost=0.10), role="dispatch")
        usage.record(session(cost=0.30), role="dispatch")

        records, bad = usage.load_all()
        self.assertEqual(bad, [])
        self.assertEqual(len(records), 1)
        self.assertAlmostEqual(records[0].cost_usd, 0.30)
        self.assertAlmostEqual(usage.totals(records)["cost_usd"], 0.30)

    def test_missing_fields_are_zero_not_an_error(self):
        rec = usage.record({"id": "ses_sparse"}, role="probe")
        self.assertIsNotNone(rec)
        self.assertEqual(rec.cost_usd, 0.0)
        self.assertEqual(rec.input_tokens, 0)
        self.assertEqual(rec.model, "")

    def test_a_record_without_an_id_is_ignored(self):
        self.assertIsNone(usage.record({"cost": 1.0}, role="dispatch"))
        self.assertEqual(usage.load_all(), ([], []))

    def test_a_corrupt_record_is_reported_not_swallowed(self):
        path = Path(usage.USAGE_DIR) / "ses_bad.json"
        path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            usage.load("ses_bad")

        records, bad = usage.load_all()
        self.assertEqual(records, [])
        self.assertEqual(bad, ["ses_bad"])

    def test_record_from_client_fetches_the_session(self):
        class Client:
            def session(self, sid):
                return session(sid) if sid == "ses_live" else None

        self.assertIsNone(usage.record_from_client(
            Client(), "ses_gone", role="probe"))
        rec = usage.record_from_client(Client(), "ses_live", role="probe",
                                       repo="podcasts")
        self.assertEqual(rec.session_id, "ses_live")
        self.assertEqual(rec.role, "probe")

    def test_a_direct_api_call_records_tokens_but_no_invented_cost(self):
        rec = usage.record_api(
            "deepseek-abc", role="summary_direct", model="deepseek-chat",
            repo="podcasts",
            usage={"prompt_tokens": 200, "completion_tokens": 50,
                   "prompt_cache_hit_tokens": 80,
                   "completion_tokens_details": {"reasoning_tokens": 10}})

        self.assertIsNotNone(rec)
        self.assertEqual(rec.source, "deepseek-api")
        self.assertEqual(rec.input_tokens, 200)
        self.assertEqual(rec.output_tokens, 50)
        self.assertEqual(rec.reasoning_tokens, 10)
        self.assertEqual(rec.cache_read_tokens, 80)
        self.assertEqual(rec.cost_usd, 0.0)
        self.assertFalse(rec.extra["cost_known"])


class UsageReportTest(unittest.TestCase):
    def setUp(self):
        self._old = usage.USAGE_DIR
        self._tmp = tempfile.TemporaryDirectory()
        usage.USAGE_DIR = Path(self._tmp.name)

    def tearDown(self):
        usage.USAGE_DIR = self._old
        self._tmp.cleanup()

    def _record(self, sid, *, days_ago=0, cost=0.10, role="dispatch",
                repo="podcasts"):
        when = int((datetime.now(UTC) - timedelta(days=days_ago))
                   .timestamp() * 1000)
        usage.record(session(sid, cost=cost, created=when, idle=when),
                     role=role, repo=repo)

    def test_totals_group_by_role_and_expose_cache_share(self):
        self._record("ses_a", cost=0.10, role="dispatch")
        self._record("ses_b", cost=0.30, role="probe")
        self._record("ses_c", cost=0.20, role="probe")

        rep = usage.report(days=30)
        self.assertEqual(rep["totals"]["sessions"], 3)
        self.assertAlmostEqual(rep["totals"]["cost_usd"], 0.60)
        self.assertEqual(rep["totals"]["input"], 3000)
        # Cache reads are part of the prompt: 1200 / (3000 + 1200), not
        # 1200 / 3000 (which printed 40% and could exceed 100%).
        self.assertAlmostEqual(rep["totals"]["cache_share"], 0.2857, places=4)

        by_role = {g["key"]: g for g in rep["by_role"]}
        self.assertEqual(by_role["probe"]["sessions"], 2)
        self.assertAlmostEqual(by_role["probe"]["cost_usd"], 0.50)
        # Ordered by cost, so the expensive stage is first.
        self.assertEqual(rep["by_role"][0]["key"], "probe")

    def test_cache_share_never_exceeds_one(self):
        usage.record(session("ses_cache"), role="probe")
        rep = usage.report(days=30)
        share = rep["totals"]["cache_share"]
        self.assertGreaterEqual(share, 0.0)
        self.assertLessEqual(share, 1.0)
        self.assertAlmostEqual(share, 400 / 1400, places=4)

    def test_model_tier_is_inferred_when_a_caller_omits_it(self):
        old_cfg = registry.CONFIG_PATH
        cfg = Path(self._tmp.name) / "foreman.json"
        cfg.write_text(json.dumps({
            "apps": {},
            "model": "paid/smart-model",
            "free_pool": ["free/model-x"],
            "free_pool_mode": "manual",
        }), encoding="utf-8")
        registry.CONFIG_PATH = cfg
        try:
            usage.record(session(
                "ses_free", model={"providerID": "free", "id": "model-x"}),
                role="critique")
            usage.record(session(
                "ses_paid", model={"providerID": "paid", "id": "smart-model"}),
                role="autoland_review")
        finally:
            registry.CONFIG_PATH = old_cfg

        self.assertEqual(usage.load("ses_free").model_tier, "free")
        self.assertEqual(usage.load("ses_paid").model_tier, "paid")
        by_tier = {g["key"]: g for g in usage.report(days=30)["by_tier"]}
        self.assertEqual(by_tier["free"]["sessions"], 1)
        self.assertEqual(by_tier["paid"]["sessions"], 1)

    def test_the_window_excludes_old_records(self):
        self._record("ses_old", days_ago=40)
        self._record("ses_new", days_ago=1)

        rep = usage.report(days=30)
        self.assertEqual(rep["totals"]["sessions"], 1)
        self.assertEqual(rep["by_role"][0]["sessions"], 1)

        all_time = usage.report(days=0)
        self.assertEqual(all_time["totals"]["sessions"], 2)

    def test_the_text_report_names_the_breakdown_and_bad_files(self):
        self._record("ses_a", cost=0.10, role="dispatch")
        (Path(usage.USAGE_DIR) / "ses_bad.json").write_text("{", encoding="utf-8")

        text = usage.format_report(usage.report(days=30), "role")
        self.assertIn("by role", text)
        self.assertIn("dispatch", text)
        self.assertIn("unreadable record(s): ses_bad", text)


class CostEstimateTest(unittest.TestCase):
    def setUp(self):
        self._old = usage.USAGE_DIR
        self._tmp = tempfile.TemporaryDirectory()
        usage.USAGE_DIR = Path(self._tmp.name)

    def tearDown(self):
        usage.USAGE_DIR = self._old
        self._tmp.cleanup()

    def _record(self, sid, *, tokens, model, days_ago=0, role="dispatch"):
        when = int((datetime.now(UTC) - timedelta(days=days_ago))
                   .timestamp() * 1000)
        s = session(sid, cost=0.0, created=when, idle=when, model=model)
        s["tokens"] = tokens
        usage.record(s, role=role)

    def test_estimate_cost_prices_every_bucket_and_reasoning_as_output(self):
        price = {"input": 0.15, "output": 0.6,
                 "cache_read": 0.003, "cache_write": 0.125}
        tokens = {"input": 1_000_000, "output": 1_000_000,
                  "reasoning": 1_000_000, "cache_read": 1_000_000,
                  "cache_write": 1_000_000}
        # 0.15 input + 0.6 * 2 (output + reasoning) + 0.003 cache read
        # + 0.125 cache write
        self.assertAlmostEqual(usage.estimate_cost(tokens, price), 1.478,
                               places=6)

    def test_missing_cache_read_rate_falls_back_to_input_rate(self):
        price = {"input": 0.5, "output": 1.0,
                 "cache_read": 0, "cache_write": 0}
        tokens = {"input": 0, "cache_read": 1_000_000}
        self.assertAlmostEqual(usage.estimate_cost(tokens, price), 0.5)

    def test_estimate_models_requires_boolean_true_for_free_flag(self):
        self._record(
            "ses_a",
            tokens={
                "input": 1_000_000, "output": 0, "reasoning": 0,
                "cache": {"read": 0, "write": 0},
            },
            model={"providerID": "open", "id": "used"},
        )
        prices = {
            "open/used": {
                "provider": "open", "model_id": "used", "name": "Used",
                "rates": {"input": 1.0, "output": 0.0,
                          "cache_read": 0.0, "cache_write": 0.0},
                "tiered": False, "free": "false",
            }
        }
        rep = usage.report(days=30, prices=prices)
        self.assertFalse(rep["model_costs"][0]["free"])

    def test_report_estimates_each_model_from_window_tokens(self):
        tokens = {"input": 1_000_000, "output": 1_000_000,
                  "reasoning": 0, "cache": {"read": 0, "write": 0}}
        self._record("ses_a", tokens=tokens,
                     model={"providerID": "open", "id": "used"})
        self._record("ses_old", tokens=tokens, days_ago=40,
                     model={"providerID": "open", "id": "used"})
        prices = {
            "open/cheap": {
                "provider": "open", "model_id": "cheap", "name": "Cheap",
                "rates": {"input": 0.1, "output": 1.0,
                          "cache_read": 0.01, "cache_write": 0.0},
                "tiered": False, "free": False,
            },
            "open/pricey": {
                "provider": "open", "model_id": "pricey", "name": "Pricey",
                "rates": {"input": 2.0, "output": 10.0,
                          "cache_read": 0.2, "cache_write": 1.0},
                "tiered": True, "free": False,
            },
            "open/used": {
                "provider": "open", "model_id": "used", "name": "Used",
                "rates": {"input": 0.5, "output": 2.0,
                          "cache_read": 0.05, "cache_write": 0.0},
                "tiered": False, "free": False,
            },
            "open/free": {
                "provider": "open", "model_id": "free", "name": "Free",
                "rates": {"input": 0.0, "output": 0.0,
                          "cache_read": 0.0, "cache_write": 0.0},
                "tiered": False, "free": True,
            },
        }
        rep = usage.report(days=30, prices=prices)
        by_key = {m["key"]: m for m in rep["model_costs"]}
        # Window excludes ses_old: 1M input + 1M output only.
        self.assertAlmostEqual(by_key["open/cheap"]["cost_usd"], 1.1)
        self.assertAlmostEqual(by_key["open/pricey"]["cost_usd"], 12.0)
        self.assertAlmostEqual(by_key["open/used"]["cost_usd"], 2.5)
        self.assertAlmostEqual(by_key["open/free"]["cost_usd"], 0.0)
        self.assertTrue(by_key["open/used"]["used"])
        self.assertFalse(by_key["open/cheap"]["used"])
        self.assertTrue(by_key["open/pricey"]["tiered"])
        self.assertTrue(by_key["open/free"]["free"])
        # Most expensive model first.
        self.assertEqual(rep["model_costs"][0]["key"], "open/pricey")

    def test_estimate_matches_used_model_through_an_alias(self):
        tokens = {"input": 1_000_000, "output": 0, "reasoning": 0,
                  "cache": {"read": 0, "write": 0}}
        self._record("ses_alias", tokens=tokens,
                     model={"providerID": "opencode-go",
                            "id": "deepseek-v4.1-flash"})
        prices = {
            "deepseek/deepseek-v4.1-flash": {
                "provider": "DeepSeek", "model_id": "deepseek-flash",
                "name": "DeepSeek V4.1 Flash",
                "rates": {"input": 0.15, "output": 0.6,
                          "cache_read": 0.003, "cache_write": 0.0},
                "tiered": False, "free": False,
                "aliases": ["deepseek-v4.1-flash"],
            },
        }
        rep = usage.report(days=30, prices=prices)
        self.assertTrue(rep["model_costs"][0]["used"])


class DispatchWiringTest(unittest.TestCase):
    """A finished dispatch turn is recorded without changing the poll result."""

    def setUp(self):
        self._old = usage.USAGE_DIR
        self._tmp = tempfile.TemporaryDirectory()
        usage.USAGE_DIR = Path(self._tmp.name)

    def tearDown(self):
        usage.USAGE_DIR = self._old
        self._tmp.cleanup()

    def test_a_finished_session_is_attributed_to_the_repo_and_task(self):
        from batch import Entry
        from dispatch import _refresh

        class Client:
            def forms(self, sid, ok404=True):
                return []

            def permissions(self, sid, ok404=True):
                return []

            def session(self, sid):
                return session(sid)

            def messages(self, sid):
                return [{"type": "idle", "outcome": "succeeded"}]

        entry = Entry(task_id="t1", repo="podcasts", status="running",
                      note="", proof=None, session_id="ses_d",
                      model="deepseek/deepseek-flash", model_tier="free")
        fresh = _refresh(Client(), entry, "podcasts")

        self.assertEqual(fresh.status, "proving")
        rec = usage.load("ses_d")
        self.assertEqual(rec.role, "dispatch")
        self.assertEqual(rec.repo, "podcasts")
        self.assertEqual(rec.task_id, "t1")
        self.assertEqual(rec.model_tier, "free")
        self.assertEqual(rec.extra["entry_status"], "succeeded")


class UsageRouteTest(LiveServerTestCase):
    def setUp(self):
        self._old = usage.USAGE_DIR
        self._old_prices = pricing.REFERENCE_PATH
        self._tmp = tempfile.TemporaryDirectory()
        usage.USAGE_DIR = Path(self._tmp.name)
        pricing.REFERENCE_PATH = Path(self._tmp.name) / "model_prices_reference.json"
        usage.record(session("ses_a", cost=0.10), role="dispatch",
                     repo="podcasts")
        pricing.REFERENCE_PATH.write_text(json.dumps({
            "as_of": "2026-12-18",
            "source": "test",
            "models": {
                "deepseek/deepseek-v4.1-flash": {
                    "key": "deepseek/deepseek-v4.1-flash",
                    "provider": "DeepSeek",
                    "model_id": "deepseek-v4.1-flash",
                    "name": "DeepSeek V4.1 Flash 1214",
                    "rates": {"input": 0.15, "output": 0.6,
                              "cache_read": 0.003, "cache_write": 0.0},
                    "tiered": False, "free": False,
                },
            },
        }), encoding="utf-8")

    def tearDown(self):
        usage.USAGE_DIR = self._old
        pricing.REFERENCE_PATH = self._old_prices
        self._tmp.cleanup()

    def test_the_usage_route_returns_totals_and_breakdowns(self):
        status, _h, body = self.request("GET", "/api/usage?days=30")
        self.assertEqual(status, 200)
        d = json.loads(body)
        self.assertEqual(d["totals"]["sessions"], 1)
        self.assertAlmostEqual(d["totals"]["cost_usd"], 0.10)
        self.assertEqual(d["by_role"][0]["key"], "dispatch")
        self.assertEqual(d["by_source"][0]["key"], "opencode")

    def test_the_usage_route_adds_catalog_cost_estimates(self):
        status, _h, body = self.request("GET", "/api/usage?days=30")
        self.assertEqual(status, 200)
        d = json.loads(body)
        self.assertEqual(d["price_catalog"]["models"], 1)
        self.assertFalse(d["price_catalog"]["stale"])
        self.assertEqual(d["price_catalog"]["as_of"], "2026-12-18")
        estimates = d["model_costs"]
        self.assertEqual(estimates[0]["key"],
                         "deepseek/deepseek-v4.1-flash")
        # session(): 1000 input, 100 output + 20 reasoning, 400 cache read.
        expected = (1000 * 0.15 + 120 * 0.6 + 400 * 0.003) / 1_000_000
        self.assertAlmostEqual(estimates[0]["cost_usd"], expected, places=6)

    def test_a_malformed_window_falls_back_to_thirty_days(self):
        status, _h, body = self.request("GET", "/api/usage?days=wat")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["days"], 30)

    def test_the_usage_page_and_script_are_served(self):
        status, _h, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b'id="page-usage"', body)
        self.assertIn(b"/static/js/usage.js", body)
        self.assertIn(b'id="usage-estimate-chart"', body)
        self.assertIn(b'id="usage-estimate-view"', body)

        status, _h, js = self.request("GET", "/static/js/usage.js")
        self.assertEqual(status, 200)
        self.assertIn(b"PAGES.usage", js)
        self.assertIn(b"paintEstimates", js)


if __name__ == "__main__":
    unittest.main()
