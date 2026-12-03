"""Light normalisation, so values that mean the same compare equal: " a " and "a", "Dana@X.com" and
"dana@x.com", "4" and 4.0, "10:00" and "10:00:00", and one instant written in two timezones.
"""
import re
from datetime import datetime, time
from decimal import Decimal, InvalidOperation

_NUMBER = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_DATETIME = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
_TIME = re.compile(r"\d{1,2}:\d{2}(:\d{2}(\.\d+)?)?")

WALL_CLOCK_NOTE = "compared as wall clock time: one side has no timezone"


def parse_time(value):
    """An ISO date-time ("2026-11-03T10:00:00Z", "2026-11-03 10:00") as a datetime, else None."""
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not _DATETIME.match(value.strip()):
        return None
    try:
        return datetime.fromisoformat(value.strip())
    except ValueError:
        return None


def _time_of_day(text):
    if not _TIME.fullmatch(text):
        return None
    hours, rest = text.split(":", 1)
    try:
        return time.fromisoformat(f"{int(hours):02d}:{rest}")
    except ValueError:
        return None


def normalize(value):
    """The value as it's compared: trimmed text (None when empty), lowercase emails, numbers as Decimal,
    date-times as datetime and times of day as time.
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    if not isinstance(value, str):
        return value
    value = value.strip()
    if not value:
        return None
    if _NUMBER.fullmatch(value):
        try:
            return Decimal(value)
        except InvalidOperation:
            pass
    if _EMAIL.fullmatch(value):
        return value.lower()
    return parse_time(value) or _time_of_day(value) or value


def _comparable(a, b):
    """a and b as instants when both carry a timezone, else both as wall clock time (wall_clock True)."""
    if (a.tzinfo is None) == (b.tzinfo is None):
        return a, b, False
    return a.replace(tzinfo=None), b.replace(tzinfo=None), True


def is_after(a, b):
    """Whether time a is after time b; None when either isn't a date-time."""
    a, b = parse_time(a), parse_time(b)
    if a is None or b is None:
        return None
    a, b, _ = _comparable(a, b)
    return a > b


def same(expected, got):
    """(equal, note): note says how the values were compared when it isn't obvious, else None."""
    expected, got = normalize(expected), normalize(got)
    if isinstance(expected, datetime) and isinstance(got, datetime):
        expected, got, wall_clock = _comparable(expected, got)
        return expected == got, WALL_CLOCK_NOTE if wall_clock else None
    return expected == got, None
