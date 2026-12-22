"""The token clock: DeepSeek's peak/off-peak state at a given moment.

The schedule, per the official pricing page: peak hours are 01:00-04:00 and
06:00-10:00 UTC, Monday through Friday, excluding Chinese public holidays;
everything else -- all weekends and Chinese public holidays in full -- is
off-peak at half price. The rail says "working hours" while off-peak and
"overtime" while full price, so the states are named from that side of the
table. The holiday lists are the State Council's published rest days.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import appstate
import pricing

UTC = timezone.utc
BEIJING = timezone(timedelta(hours=8))


def utc(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=UTC)


class PeakStateTest(unittest.TestCase):
    """state_at: ("working" | "overtime", the UTC minute the state flips)."""

    def test_a_morning_window_is_overtime(self):
        state, until = pricing.state_at(utc(2026, 10, 14, 1, 30))
        self.assertEqual(state, "overtime")
        self.assertEqual(until, utc(2026, 10, 14, 4, 0))

    def test_the_afternoon_window_is_overtime(self):
        state, until = pricing.state_at(utc(2026, 10, 14, 7, 0))
        self.assertEqual(state, "overtime")
        self.assertEqual(until, utc(2026, 10, 14, 10, 0))

    def test_the_beijing_lunch_gap_is_working(self):
        state, until = pricing.state_at(utc(2026, 10, 14, 4, 30))
        self.assertEqual(state, "working")
        self.assertEqual(until, utc(2026, 10, 14, 6, 0))

    def test_before_the_first_window_is_working(self):
        state, until = pricing.state_at(utc(2026, 10, 14, 0, 30))
        self.assertEqual(state, "working")
        self.assertEqual(until, utc(2026, 10, 14, 1, 0))

    def test_a_weekday_evening_counts_to_tomorrow_morning(self):
        state, until = pricing.state_at(utc(2026, 10, 14, 12, 0))
        self.assertEqual(state, "working")
        self.assertEqual(until, utc(2026, 10, 15, 1, 0))

    def test_the_windows_are_half_open(self):
        """01:00 is already peak; 04:00 is already off-peak."""
        self.assertEqual(pricing.state_at(utc(2026, 10, 14, 1, 0))[0],
                         "overtime")
        self.assertEqual(pricing.state_at(utc(2026, 10, 14, 4, 0))[0],
                         "working")

    def test_the_weekend_is_working_all_day(self):
        """Saturday 02:00 UTC is a window hour on a weekday; the day is what
        decides."""
        state, until = pricing.state_at(utc(2026, 10, 17, 2, 0))
        self.assertEqual(state, "working")
        self.assertEqual(until, utc(2026, 10, 19, 1, 0))

    def test_friday_evening_runs_through_the_weekend(self):
        state, until = pricing.state_at(utc(2026, 10, 16, 12, 0))
        self.assertEqual(state, "working")
        self.assertEqual(until, utc(2026, 10, 19, 1, 0))

    def test_a_swap_in_saturday_is_still_working(self):
        """Oct 10 is a State Council make-up workday in China, but the docs
        say weekends are off-peak in full, so it reads working."""
        state, until = pricing.state_at(utc(2026, 10, 10, 1, 30))
        self.assertEqual(state, "working")
        self.assertEqual(until, utc(2026, 10, 12, 1, 0))

    def test_a_holiday_weekday_is_working_all_day(self):
        """Tue Oct 6 is inside National Day (1-7); the next peak window is
        Thursday morning."""
        state, until = pricing.state_at(utc(2026, 10, 6, 1, 30))
        self.assertEqual(state, "working")
        self.assertEqual(until, utc(2026, 10, 8, 1, 0))

    def test_a_holiday_friday_bridges_into_the_weekend(self):
        """Fri Sep 25 is Mid-Autumn; nothing peaks until Monday."""
        state, until = pricing.state_at(utc(2026, 9, 25, 7, 0))
        self.assertEqual(state, "working")
        self.assertEqual(until, utc(2026, 9, 28, 1, 0))

    def test_spring_festival_runs_to_the_next_workday(self):
        """A nine-day holiday block: Mon Feb 16 is a rest day, and Feb 24 is
        the next workday."""
        state, until = pricing.state_at(utc(2026, 2, 16, 1, 30))
        self.assertEqual(state, "working")
        self.assertEqual(until, utc(2026, 2, 24, 1, 0))

    def test_a_beijing_zoned_moment_reads_the_same(self):
        state, until = pricing.state_at(
            datetime(2026, 10, 14, 9, 30, tzinfo=BEIJING))
        self.assertEqual(state, "overtime")
        self.assertEqual(until, utc(2026, 10, 14, 4, 0))

    def test_the_block_names_the_state_and_the_flip(self):
        self.assertEqual(
            pricing.block(utc(2026, 10, 14, 1, 30)),
            {"state": "overtime", "until": "2026-10-14T04:00:00Z"})

    def test_cache_lock_protects_concurrent_state_at_calls(self):
        import threading

        self.assertTrue(hasattr(pricing, "_CACHE_LOCK"))
        errors = []
        results = []
        moments = [
            utc(2026, 10, 14, 1, 30),
            utc(2026, 10, 14, 4, 30),
            utc(2026, 10, 14, 7, 0),
            utc(2026, 10, 17, 2, 0),
        ]

        def worker(idx):
            try:
                for step in range(40):
                    dt = moments[(idx + step) % len(moments)]
                    results.append((dt, pricing.state_at(dt)))
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 320)
        for dt, got in results:
            expected_state = "overtime" if pricing.is_peak(dt) else "working"
            self.assertEqual(got[0], expected_state)

    def test_holiday_calendar_extensibility_and_post_2026_warning(self):
        self.assertTrue(pricing.holiday_calendar_known(utc(2026, 10, 14, 1, 30)))
        self.assertFalse(pricing.holiday_calendar_known(utc(2027, 1, 1, 2, 0)))

        blk_2027 = pricing.block(utc(2027, 1, 1, 2, 0))
        self.assertFalse(blk_2027.get("holiday_calendar_known", True))
        self.assertIn("2027", blk_2027.get("warning", ""))

        # Registering 2027 holidays via HOLIDAY_RANGES_BY_YEAR updates lookup dynamically
        orig = dict(pricing.HOLIDAY_RANGES_BY_YEAR)
        try:
            pricing.HOLIDAY_RANGES_BY_YEAR[2027] = (("2027-01-01", "2027-01-03"),)
            self.assertTrue(pricing.holiday_calendar_known(utc(2027, 1, 1, 2, 0)))
            self.assertFalse(pricing.is_peak(utc(2027, 1, 1, 2, 0)))
            blk_known = pricing.block(utc(2027, 1, 1, 2, 0))
            self.assertNotIn("warning", blk_known)
        finally:
            pricing.HOLIDAY_RANGES_BY_YEAR.clear()
            pricing.HOLIDAY_RANGES_BY_YEAR.update(orig)

    def test_holidays_path_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "holidays.json"
            path.write_text(json.dumps({
                "2027": [["2027-01-01", "2027-01-03"]],
            }), encoding="utf-8")
            old_path = pricing.HOLIDAYS_PATH
            try:
                pricing.HOLIDAYS_PATH = path
                self.assertTrue(pricing.holiday_calendar_known(utc(2027, 1, 1, 2, 0)))
                self.assertFalse(pricing.is_peak(utc(2027, 1, 1, 2, 0)))
                state, until = pricing.state_at(utc(2027, 1, 1, 2, 0))
                self.assertEqual(state, "working")
                self.assertEqual(until, utc(2027, 1, 4, 1, 0))
                blk = pricing.block(utc(2027, 1, 1, 2, 0))
                self.assertNotIn("warning", blk)
                self.assertNotIn("holiday_calendar_known", blk)
            finally:
                pricing.HOLIDAYS_PATH = old_path

    def test_foreman_holidays_path_env_override_and_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "env_holidays.json"
            env_path.write_text(json.dumps({
                "2028": [["2028-01-03", "2028-01-03"]],
            }), encoding="utf-8")
            mod_path = Path(tmp) / "mod_holidays.json"
            mod_path.write_text(json.dumps({
                "2028": [["2028-01-04", "2028-01-04"]],
            }), encoding="utf-8")
            old_path = pricing.HOLIDAYS_PATH
            try:
                pricing.HOLIDAYS_PATH = None
                with mock.patch.dict(os.environ, {"FOREMAN_HOLIDAYS_PATH": str(env_path)}):
                    self.assertTrue(pricing.holiday_calendar_known(utc(2028, 1, 3, 2, 0)))
                    self.assertFalse(pricing.is_peak(utc(2028, 1, 3, 2, 0)))
                    self.assertNotIn("warning", pricing.block(utc(2028, 1, 3, 2, 0)))

                    pricing.HOLIDAYS_PATH = mod_path
                    self.assertTrue(pricing.is_peak(utc(2028, 1, 3, 2, 0)))
                    self.assertFalse(pricing.is_peak(utc(2028, 1, 4, 2, 0)))
            finally:
                pricing.HOLIDAYS_PATH = old_path

    def test_malformed_holiday_overrides_do_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad_holidays.json"
            path.write_text(json.dumps({
                "not_a_year": [["2027-01-01", "2027-01-01"]],
                "2027": [
                    ["not-a-date", "2027-01-03"],
                    ["2027-02-30", "2027-03-01"],
                    ["2027-01-05", "2027-01-01"],
                    [None, "2027-01-02"],
                    ["2027-01-01"],
                    "2027-01-02",
                    ["2027-01-04", "2027-01-04"],
                ],
                "2028": [["invalid", "date"], ["2028-05-05", "2028-05-01"]],
                "2029": "2029-01-01",
            }), encoding="utf-8")
            old_path = pricing.HOLIDAYS_PATH
            try:
                pricing.HOLIDAYS_PATH = path
                # Valid pair in 2027 still applies without crashing on invalid siblings
                self.assertFalse(pricing.is_peak(utc(2027, 1, 4, 2, 0)))
                self.assertEqual(pricing.block(utc(2027, 1, 4, 2, 0))["state"], "working")

                # Invalid-only 2028 and non-list 2029 do not crash is_peak/block
                self.assertTrue(pricing.is_peak(utc(2028, 1, 3, 2, 0)))
                blk_2028 = pricing.block(utc(2028, 1, 3, 2, 0))
                self.assertEqual(blk_2028["state"], "overtime")
                self.assertFalse(blk_2028.get("holiday_calendar_known", True))

                self.assertTrue(pricing.is_peak(utc(2029, 1, 1, 2, 0)))
                self.assertEqual(pricing.block(utc(2029, 1, 1, 2, 0))["state"], "overtime")

                # Corrupt JSON file falls back cleanly
                path.write_text("{corrupt", encoding="utf-8")
                self.assertFalse(pricing.is_peak(utc(2026, 10, 6, 1, 30)))
                self.assertEqual(pricing.block(utc(2026, 10, 6, 1, 30))["state"], "working")
            finally:
                pricing.HOLIDAYS_PATH = old_path

    def test_scan_and_state_at_read_holiday_config_at_most_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "holidays.json"
            path.write_text(json.dumps({
                "2027": [["2027-01-01", "2027-01-03"]],
            }), encoding="utf-8")
            old_path = pricing.HOLIDAYS_PATH
            try:
                pricing.HOLIDAYS_PATH = path
                with pricing._CACHE_LOCK:
                    pricing._CACHE.clear()

                with (
                    mock.patch.object(
                        pricing, "_configured_holiday_ranges",
                        wraps=pricing._configured_holiday_ranges,
                    ) as spy_ranges,
                    mock.patch.object(
                        appstate, "read_json", wraps=appstate.read_json,
                    ) as spy_read,
                    mock.patch.object(
                        pricing, "_expand", wraps=pricing._expand,
                    ) as spy_expand,
                ):
                    state, until = pricing.state_at(utc(2026, 2, 16, 1, 30))
                    self.assertEqual(state, "working")
                    self.assertEqual(until, utc(2026, 2, 24, 1, 0))
                    self.assertLessEqual(spy_ranges.call_count, 1)
                    self.assertLessEqual(spy_read.call_count, 1)
                    self.assertLessEqual(spy_expand.call_count, 1)

                with (
                    mock.patch.object(
                        pricing, "_configured_holiday_ranges",
                        wraps=pricing._configured_holiday_ranges,
                    ) as spy_ranges,
                    mock.patch.object(
                        appstate, "read_json", wraps=appstate.read_json,
                    ) as spy_read,
                    mock.patch.object(
                        pricing, "_expand", wraps=pricing._expand,
                    ) as spy_expand,
                ):
                    state, until = pricing._scan(utc(2026, 2, 16, 1, 30))
                    self.assertEqual(state, "working")
                    self.assertEqual(until, utc(2026, 2, 24, 1, 0))
                    self.assertLessEqual(spy_ranges.call_count, 1)
                    self.assertLessEqual(spy_read.call_count, 1)
                    self.assertLessEqual(spy_expand.call_count, 1)
            finally:
                pricing.HOLIDAYS_PATH = old_path


class ReferencePricesTest(unittest.TestCase):
    def setUp(self):
        self._old_path = pricing.REFERENCE_PATH
        self._tmp = tempfile.TemporaryDirectory()
        pricing.REFERENCE_PATH = Path(self._tmp.name) / "model_prices_reference.json"

    def tearDown(self):
        pricing.REFERENCE_PATH = self._old_path
        self._tmp.cleanup()

    def _write_reference(self, payload: dict) -> None:
        pricing.REFERENCE_PATH.write_text(json.dumps(payload), encoding="utf-8")

    def test_loads_curated_reference_prices_and_metadata(self):
        self._write_reference({
            "as_of": "2026-12-18",
            "source": "test source",
            "models": {
                "open/model": {
                    "key": "open/model",
                    "provider": "Open",
                    "model_id": "model",
                    "name": "Test Model",
                    "rates": {"input": 1.0, "output": 2.0,
                              "cache_read": 0.1, "cache_write": 0.25},
                    "tiered": True,
                    "free": False,
                    "aliases": ["model-alias"],
                    "released": "2026-12-17",
                },
            },
        })
        prices, meta = pricing.reference_catalog(
            now=datetime(2026, 12, 18, tzinfo=UTC))
        self.assertEqual(meta, {
            "as_of": "2026-12-18", "source": "test source",
            "models": 1, "stale": False,
        })
        got = prices["open/model"]
        self.assertEqual(got["rates"], {
            "input": 1.0, "output": 2.0,
            "cache_read": 0.1, "cache_write": 0.25,
        })
        self.assertEqual(got["name"], "Test Model")
        self.assertEqual(got["aliases"], ["model-alias"])
        self.assertTrue(got["tiered"])

    def test_free_flag_is_only_boolean_true(self):
        self._write_reference({
            "as_of": "2026-12-18", "source": "test",
            "models": {
                "open/paid": {"rates": {"input": 1, "output": 2}, "free": "false"},
                "open/gift": {"rates": {"input": 1, "output": 2}, "free": True},
            },
        })
        prices, _meta = pricing.reference_catalog(now=datetime(2026, 12, 18, tzinfo=UTC))
        self.assertFalse(prices["open/paid"]["free"])
        self.assertTrue(prices["open/gift"]["free"])

    def test_bundled_reference_catalog_has_latest_major_and_newer_models(self):
        pricing.REFERENCE_PATH = None
        prices, meta = pricing.reference_catalog(
            now=datetime(2026, 12, 18, tzinfo=UTC))
        self.assertEqual(meta["as_of"], "2026-12-18")
        self.assertFalse(meta["stale"])
        self.assertGreaterEqual(len(prices), 35)
        expected = {
            "mistral/mistral-5-flash": (0.21, 0.60, 0.025),
            "mistral/mistral-5-nano": (0.105, 0.30, 0.0125),
            "amazon/ergo-1.0": (1.0, 3.0, 0.03),
            "thinkingmachines/inkling": (1.0, 4.05, 0.17),
            "thinkingmachines/inkling-2-small": (0.3, 1.0, 0.03),
            "thinkingmachines/inkling-2-mini": (0.15, 0.5, 0.015),
            "openai/gpt-6.3-astra": (8.0, 40.0, 0.4),
            "anthropic/claude-opus-5-5": (4.0, 20.0, 0.2),
            "deepseek/deepseek-v4.1-flash": (0.15, 0.60, 0.003),
        }
        for key, (inp, out, cache_read) in expected.items():
            got = prices[key]
            self.assertEqual(got["rates"]["input"], inp, key)
            self.assertEqual(got["rates"]["output"], out, key)
            self.assertEqual(got["rates"]["cache_read"], cache_read, key)
        self.assertIn("deepseek-v4.1-flash",
                      prices["deepseek/deepseek-v4.1-flash"]["aliases"])
        self.assertTrue(prices["openai/gpt-6.3-astra"]["tiered"])
        for key, got in prices.items():
            self.assertTrue(got["provider"], key)
            self.assertTrue(got["model_id"], key)
            self.assertTrue(got["name"], key)
            self.assertTrue(all(v >= 0 for v in got["rates"].values()), key)

    def test_missing_or_corrupt_reference_file_is_empty_not_error(self):
        prices, meta = pricing.reference_catalog()
        self.assertEqual(prices, {})
        self.assertEqual(meta["models"], 0)
        self.assertTrue(meta["stale"])

        pricing.REFERENCE_PATH.write_text("{broken", encoding="utf-8")
        prices, meta = pricing.reference_catalog()
        self.assertEqual(prices, {})
        self.assertTrue(meta["stale"])

    def test_reference_ages_into_stale_after_limit(self):
        self._write_reference({
            "as_of": "2026-12-18", "source": "test",
            "models": {"open/model": {"rates": {"input": 1, "output": 2},
                                      "provider": "Open", "model_id": "model"}},
        })
        _prices, meta = pricing.reference_catalog(
            now=datetime(2026, 12, 18, tzinfo=UTC))
        self.assertFalse(meta["stale"])
        _prices, meta = pricing.reference_catalog(
            now=datetime(2027, 4, 1, tzinfo=UTC))
        self.assertTrue(meta["stale"])


if __name__ == "__main__":
    unittest.main()
