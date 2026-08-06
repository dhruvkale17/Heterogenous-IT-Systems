"""Human-readable date formatting for everything the user reads.

ISO (`YYYY-MM-DD`) stays the machine format everywhere - tool arguments, the
HTML date inputs, and anything scraped back out of the page. It is only
converted for display, so the two never get confused.

The weekday is deliberately included in confirmations. A wrong date is very
hard to spot as "2026-08-10" but obvious as "Monday, 10 August 2026" when
you asked for a Thursday - which is exactly how BUG-007 was caught. Showing
the weekday makes every proposed date self-checking, including far-future
ones the anchor table cannot cover.
"""

from __future__ import annotations

from datetime import date
from typing import Optional


def format_human(value: date, with_weekday: bool = True) -> str:
    """`date(2026, 8, 13)` -> "Thursday, 13 August 2026" (or without weekday)."""
    stem = f"{value.day} {value.strftime('%B')} {value.year}"
    return f"{value.strftime('%A')}, {stem}" if with_weekday else stem


def parse_iso(iso: str) -> Optional[date]:
    try:
        return date.fromisoformat(iso)
    except (ValueError, TypeError):
        return None


def format_range(start_iso: str, end_iso: str) -> str:
    """One date if the range is a single day, otherwise "X to Y".

    The year is dropped from the start date when both ends share it, so a
    normal multi-day request reads as "Monday, 10 to Wednesday, 12 August
    2026" rather than repeating "2026" twice.
    """
    start, end = parse_iso(start_iso), parse_iso(end_iso)
    if start is None or end is None:
        return f"{start_iso} to {end_iso}" if start_iso != end_iso else start_iso
    if start == end:
        return format_human(start)
    if (start.year, start.month) == (end.year, end.month):
        return f"{start.strftime('%A')}, {start.day} to {format_human(end)}"
    return f"{format_human(start)} to {format_human(end)}"
