"""Opening-hours evaluation and data-freshness helpers.

The OSM ``opening_hours`` syntax is large. We deliberately implement a small,
conservative subset and return ``unknown`` for anything we cannot parse, so
the planner never claims a business is open based on an ununderstood string.

Supported syntax:
  * ``24/7``
  * rules separated by ``;``: ``Mo-Fr 06:00-21:00; Sa,Su 08:00-20:00``
  * day lists and ranges: ``Mo,We,Fr``, ``Mo-Fr``, ``Sa-Su``
  * the ``off`` keyword: ``Mo off``
  * multiple time ranges per rule: ``Mo-Fr 11:00-14:00,17:00-21:00``
  * overnight ranges: ``22:00-02:00`` (spills into the next day)
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

DAY_CODES = ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")
DAY_INDEX = {d: i for i, d in enumerate(DAY_CODES)}

_TIME_RANGE = re.compile(r"^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$")


@dataclass(frozen=True)
class OpenStatus:
    status: str          # "open" | "closed" | "unknown"
    parsed: bool
    reason: str | None = None

    @property
    def is_known(self) -> bool:
        return self.status in ("open", "closed")


def _parse_days(spec: str) -> set[int] | None:
    """Parse ``Mo-Fr`` / ``Mo,We,Fr`` / ``Sa-Su`` into weekday indices (Mon=0)."""
    spec = spec.strip()
    if not spec:
        return None
    days: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = [p.strip() for p in part.split("-", 1)]
            if a not in DAY_INDEX or b not in DAY_INDEX:
                return None
            start, end = DAY_INDEX[a], DAY_INDEX[b]
            step = (end - start) % 7
            days.update((start + k) % 7 for k in range(step + 1))
        else:
            if part not in DAY_INDEX:
                return None
            days.add(DAY_INDEX[part])
    return days or None


def _parse_time(h: str, m: str) -> int | None:
    hh, mm = int(h), int(m)
    if hh == 24 and mm == 0:
        return 24 * 60
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return hh * 60 + mm
    return None


@dataclass(frozen=True)
class _Rule:
    days: frozenset[int] | None      # None means "every day"
    windows: tuple[tuple[int, int], ...]  # (start_min, end_min), end may be > 1440 or 1440
    off: bool = False


def _parse(text: str) -> list[_Rule] | None:
    text = text.strip()
    if not text:
        return []
    rules: list[_Rule] = []
    for raw in text.split(";"):
        rule = raw.strip()
        if not rule:
            continue
        low = rule.lower()
        if low == "open":
            rules.append(_Rule(None, ((0, 1440),)))
            continue
        if low == "closed":
            rules.append(_Rule(None, (), off=True))
            continue
        if low == "24/7":
            rules.append(_Rule(None, ((0, 1440),)))
            continue
        # A rule is "<day spec> <times|off>" or just "<times>" (inherits previous days)
        m = re.match(r"^([A-Za-z,\-]+)\s+(.*)$", rule)
        if m and m.group(1) != "off":
            days = _parse_days(m.group(1))
            if days is None:
                return None
            rest = m.group(2).strip()
        else:
            days = None
            rest = rule
        if rest.lower() in ("off", "closed"):
            rules.append(_Rule(None if days is None else frozenset(days), (), off=True))
            continue
        windows: list[tuple[int, int]] = []
        for token in rest.split(","):
            tm = _TIME_RANGE.match(token.strip())
            if not tm:
                return None
            start = _parse_time(tm.group(1), tm.group(2))
            end = _parse_time(tm.group(3), tm.group(4))
            if start is None or end is None:
                return None
            if end <= start:
                end += 1440  # overnight window
            windows.append((start, end))
        if not windows:
            return None
        prev_days = rules[-1].days if (days is None and rules) else (None if days is None else frozenset(days))
        rules.append(_Rule(prev_days, tuple(windows)))
    return rules


def evaluate_opening_hours(opening_hours: str | None, when: datetime) -> OpenStatus:
    """Return whether ``opening_hours`` says the place is open at ``when``.

    Anything not understood yields ``status="unknown"`` with ``parsed=False``.
    """
    if opening_hours is None or not str(opening_hours).strip():
        return OpenStatus("unknown", parsed=False, reason="no opening_hours")

    rules = _parse(str(opening_hours))
    if not rules:
        return OpenStatus("unknown", parsed=False, reason="unparseable opening_hours")

    weekday = when.weekday()  # Mon=0
    minute = when.hour * 60 + when.minute

    def in_window(start: int, end: int, day: int, minutes: int) -> bool:
        if end <= 1440:
            return day == weekday and start <= minutes < end
        # overnight: [start, 1440) on `day`, [0, end-1440) on the next day
        return (day == weekday and minutes >= start) or (
            (day + 1) % 7 == weekday and minutes < end - 1440
        )

    # First pass: explicit "open" windows (checked for today and yesterday's spill-over)
    for rule in rules:
        if rule.off:
            continue
        for start, end in rule.windows:
            for anchor_day in (weekday, (weekday - 1) % 7):
                if rule.days is not None and anchor_day not in rule.days:
                    continue
                if in_window(start, end, anchor_day, minute):
                    return OpenStatus("open", parsed=True)
    # Second pass: explicit "off" rules
    for rule in rules:
        if rule.off and (rule.days is None or weekday in rule.days):
            # If the rule lists explicit open windows for the same day earlier,
            # the open window already returned above, so reaching here means closed.
            return OpenStatus("closed", parsed=True)
    return OpenStatus("closed", parsed=True)


def clock_from_minutes(minutes: float) -> str:
    """Format minutes-since-midnight as ``HH:MM`` (mod 24h)."""
    m = int(round(minutes)) % (24 * 60)
    return f"{m // 60:02d}:{m % 60:02d}"


def minutes_from_clock(text: str) -> int:
    """Parse ``HH:MM`` (24h) into minutes since midnight."""
    hh, mm = text.split(":")
    return int(hh) * 60 + int(mm)


def clock_datetime(depart_min: int, offset_min: float) -> datetime:
    """Map an itinerary clock offset onto a concrete datetime (date = 2026-01-05, a Monday)."""
    base = datetime(2026, 1, 5, 0, 0)  # Monday
    return base + timedelta(minutes=depart_min + offset_min)
