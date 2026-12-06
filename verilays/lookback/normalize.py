"""Light normalisation, so values that mean the same compare equal: " a " and "a", "Dana@X.com" and
"dana@x.com", "4" and 4.0, "10:00" and "10:00:00", "TRUE" and true, and one instant written in two timezones.
"""
import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation

_NUMBER = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)")
# "0501234567" or "007": a phone number or an id, where the leading zero matters. "0" and "0.5" are numbers.
_LEADING_ZERO = re.compile(r"[+-]?0\d")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_DATETIME = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
_TIME = re.compile(r"\d{1,2}:\d{2}(:\d{2}(\.\d+)?)?")

WALL_CLOCK_ONE_SIDE = "compared as wall clock time: one side has no timezone"
WALL_CLOCK_BOTH_NAIVE = "compared as wall clock time"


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
    """The value as it's compared: trimmed text (None when empty), "true"/"false" as booleans,
    lowercase emails, numbers as Decimal
    (text when it starts with a 0 that matters, like a phone number),
    date-times as datetime and times of day as time.
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    if isinstance(value, (datetime, time, Decimal)):
        return value
    if isinstance(value, date):
        # A database date column: compared as the text "2026-11-03", the way a call sends it.
        return value.isoformat()
    if not isinstance(value, str):
        # A uuid, or another database type: compared by its text, the way a call sends it.
        value = str(value)
    value = value.strip()
    if not value:
        return None
    # A flag is a flag whether the system stores a real boolean or a spreadsheet writes "TRUE".
    if value.lower() in ("true", "false"):
        return value.lower() == "true"
    if _NUMBER.fullmatch(value) and not _LEADING_ZERO.match(value):
        try:
            return Decimal(value)
        except InvalidOperation:
            pass
    if _EMAIL.fullmatch(value):
        return value.lower()
    return parse_time(value) or _time_of_day(value) or value


LEADING_ZERO_LOST = "compared as numbers: one side has a leading zero the other lost (a spreadsheet drops it)"


def _lost_leading_zero(text, number):
    """"0501234567" and 501234567: one phone number, after a spreadsheet dropped the zero."""
    return (isinstance(text, str) and isinstance(number, Decimal) and _LEADING_ZERO.match(text) is not None
            and text.lstrip("+-").isdigit() and Decimal(text) == number)


def _comparable(a, b):
    """(a, b, note): instants when both carry a timezone; otherwise wall-clock forms plus a note."""
    if a.tzinfo is not None and b.tzinfo is not None:
        return a, b, None
    if a.tzinfo is None and b.tzinfo is None:
        return a, b, WALL_CLOCK_BOTH_NAIVE
    return a.replace(tzinfo=None), b.replace(tzinfo=None), WALL_CLOCK_ONE_SIDE


def is_after(a, b, margin=timedelta(0)):
    """Whether time a is after time b plus margin; None when either isn't a date-time."""
    a, b = parse_time(a), parse_time(b)
    if a is None or b is None:
        return None
    a, b, _ = _comparable(a, b)
    return a > b + margin


def same(expected, got):
    """(equal, note): note says how the values were compared when it isn't obvious, else None.

    A single expected value against a list (an event's attendees) is equal when the list holds it.
    """
    if isinstance(got, (list, tuple)) and not isinstance(expected, (list, tuple)):
        for item in got:
            equal, note = same(expected, item)
            if equal:
                return True, note
        return False, None
    if isinstance(got, (list, tuple)) and isinstance(expected, (list, tuple)):
        return sorted(map(str, map(normalize, expected))) == sorted(map(str, map(normalize, got))), None
    expected, got = normalize(expected), normalize(got)
    if _lost_leading_zero(expected, got) or _lost_leading_zero(got, expected):
        return True, LEADING_ZERO_LOST
    if isinstance(expected, datetime) and isinstance(got, datetime):
        expected, got, note = _comparable(expected, got)
        return expected == got, note
    return expected == got, None
