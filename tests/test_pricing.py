"""The token clock: DeepSeek's peak/off-peak state at a given moment.

The schedule, per the official pricing page: peak hours are 01:00-04:00 and
06:00-10:00 UTC, Monday through Friday, excluding Chinese public holidays;
everything else -- all weekends and Chinese public holidays in full -- is
off-peak at half price. The rail says "working hours" while off-peak and
"overtime" while full price, so the states are named from that side of the
table. The holiday lists are the State Council's published rest days.
"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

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


if __name__ == "__main__":
    unittest.main()
