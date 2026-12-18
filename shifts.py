"""
Observing shift hours through the year.

Transcribed from the UMBC Observatory Handbook, Appendix A (Tables 1 and 2). The year
is a fixed calendar of schedule cycles (the rows of Table 2), each with a "class" of night. A
cycle starts on the Monday closest to its anchor date, every year; no sunrise/sunset
calculation is involved.

Edit CLASSES for the hours and CYCLES for the calendar. Shift offsets and lengths
are in hours from the ES1 start; all times are local clock time. The last shifts are
clipped to the end of the night (the handbook's "running until" time).
"""

import datetime

# label -> (ES1 start, end of night, {shift: (hours after ES1 start, length in hours)})
CLASSES = {
    "9-10 hour night": ((19, 30), (6, 0), {
        "ES1": (0, 6), "ES2": (1, 6),
        "GS1": (6, 5), "GS2": (7, 4),
    }),
    "11 hour night": ((18, 45), (6, 30), {
        "ES1": (0, 6), "ES2": (1, 6),
        "GS1": (6, 6), "GS2": (7, 5),
    }),
    "12 hour night": ((18, 0), (7, 0), {
        "ES1": (0, 7), "ES2": (1, 7),
        "GS1": (7, 6), "GS2": (8, 5),
    }),
    "13 hour night": ((17, 0), (7, 0), {
        "ES1": (0, 5), "ES2": (1, 5),
        "MS1": (5, 4), "MS2": (6, 4),
        "GS1": (9, 5), "GS2": (10, 4),
    }),
    "14-15 hour night": ((16, 0), (7, 30), {
        "ES1": (0, 5), "ES2": (1, 5),
        "MS1": (5, 6), "MS2": (6, 5),
        "GS1": (11, 5), "GS2": (11, 5),
    }),
}

# The schedule cycles (the rows of Table 2): (month, day, class of night that cycle runs).
# Each cycle starts on the Monday closest to that date, every year, and runs until the next one.
CYCLES = [
    (2, 24, "13 hour night"),
    (3, 24, "12 hour night"),
    (4, 28, "11 hour night"),
    (5, 26, "9-10 hour night"),
    (6, 24, "9-10 hour night"),
    (7, 22, "9-10 hour night"),
    (8, 26, "11 hour night"),
    (9, 23, "12 hour night"),
    (10, 28, "13 hour night"),
    (11, 25, "14-15 hour night"),
    (12, 23, "14-15 hour night"),
    (1, 27, "14-15 hour night"),
]


def closest_monday(day: datetime.date) -> datetime.date:
    """The Monday nearest to `day` (the one before it for Mon-Thu, the one after for Fri-Sun)."""
    back = day.weekday()
    return day - datetime.timedelta(days=back) if back <= 3 else day + datetime.timedelta(days=7 - back)


def _cycle_starts(date: datetime.date) -> list:
    """(start date, class label) for the cycles around `date`, in date order."""
    return sorted(
        (closest_monday(datetime.date(year, month, day)), label)
        for year in (date.year - 1, date.year, date.year + 1)
        for month, day, label in CYCLES
    )


def cycle_start(date: datetime.date) -> datetime.date:
    """First night of the schedule cycle that contains `date`."""
    return [start for start, _ in _cycle_starts(date) if start <= date][-1]


def cycle_bounds(date: datetime.date):
    """(first night, last night) of the schedule cycle that contains `date`."""
    starts = [start for start, _ in _cycle_starts(date)]
    first = cycle_start(date)
    return first, next(s for s in starts if s > first) - datetime.timedelta(days=1)


def class_for(date: datetime.date) -> str:
    """Label of the class of night in effect on `date`."""
    return [label for start, label in _cycle_starts(date) if start <= date][-1]


def has_midnight_shifts(date: datetime.date) -> bool:
    return "MS1" in CLASSES[class_for(date)][2]


def shift_windows(date: datetime.date) -> dict:
    """{shift: (start, end)} as datetimes for the night that starts on `date`."""
    (sh, sm), (eh, em), spec = CLASSES[class_for(date)]
    first = datetime.datetime.combine(date, datetime.time(sh, sm))
    night_end = datetime.datetime.combine(date + datetime.timedelta(days=1), datetime.time(eh, em))
    windows = {}
    for name, (offset, length) in spec.items():
        start = first + datetime.timedelta(hours=offset)
        windows[name] = (start, min(start + datetime.timedelta(hours=length), night_end))
    return windows


def describe(date: datetime.date, shift: str):
    """'17:00-22:00' for the shift on that night, or None if there is no such shift."""
    window = shift_windows(date).get(shift)
    if not window:
        return None
    return f"{window[0]:%H:%M}-{window[1]:%H:%M}"
