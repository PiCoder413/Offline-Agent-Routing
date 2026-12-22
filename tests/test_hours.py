from datetime import datetime

import pytest

from roadtrip.hours import (
    clock_datetime,
    clock_from_minutes,
    evaluate_opening_hours,
    minutes_from_clock,
)

MON = datetime(2026, 1, 5, 10, 0)   # Monday
SAT = datetime(2026, 1, 10, 10, 0)  # Saturday


@pytest.mark.parametrize(
    "spec,when,expected",
    [
        ("24/7", MON, "open"),
        ("Mo-Fr 06:00-21:00", MON, "open"),
        ("Mo-Fr 06:00-21:00", SAT, "closed"),
        ("Mo-Fr 06:00-21:00", datetime(2026, 1, 5, 22, 0), "closed"),
        ("Mo-Fr 06:00-21:00", datetime(2026, 1, 5, 5, 59), "closed"),
        ("Mo-Fr 11:00-14:00,17:00-21:00", datetime(2026, 1, 5, 15, 0), "closed"),
        ("Mo-Fr 11:00-14:00,17:00-21:00", datetime(2026, 1, 5, 12, 0), "open"),
        ("Mo-Fr 11:00-14:00,17:00-21:00", datetime(2026, 1, 5, 18, 30), "open"),
        ("Mo-Fr 11:00-14:00; Sa,Su 08:00-20:00", SAT, "open"),
        ("Mo-Fr 11:00-14:00; Sa,Su 08:00-20:00", datetime(2026, 1, 10, 21, 0), "closed"),
        ("Mo-Fr 11:00-14:00; Sa,Su 08:00-20:00", datetime(2026, 1, 5, 12, 0), "open"),
        ("Mo-Fr 11:00-14:00; Sa,Su 08:00-20:00", MON, "closed"),  # Monday 10:00 is before opening
        ("Mo off", MON, "closed"),
        ("22:00-02:00", datetime(2026, 1, 5, 23, 0), "open"),
        ("22:00-02:00", datetime(2026, 1, 6, 1, 0), "open"),   # Tuesday 01:00 (spill-over)
        ("22:00-02:00", datetime(2026, 1, 6, 3, 0), "closed"),
        ("Sa-Su 08:00-20:00", SAT, "open"),
        ("sunrise-sunset", MON, "unknown"),
        ("Mo-Fr 09:00-17:00; PH off", MON, "unknown"),
        (None, MON, "unknown"),
        ("", MON, "unknown"),
    ],
)
def test_opening_hours(spec, when, expected):
    assert evaluate_opening_hours(spec, when).status == expected


def test_clock_helpers():
    assert minutes_from_clock("21:00") == 21 * 60
    assert clock_from_minutes(21 * 60 + 30) == "21:30"
    assert clock_from_minutes(24 * 60 + 5) == "00:05"
    assert clock_datetime(8 * 60, 0).weekday() == 0  # base date is a Monday
    assert clock_datetime(8 * 60, 90).hour == 9 and clock_datetime(8 * 60, 90).minute == 30
