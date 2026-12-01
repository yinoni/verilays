import datetime
from zoneinfo import ZoneInfo

TIMEZONE = ZoneInfo("Asia/Jerusalem")
# Friday and Saturday: many businesses in Israel are closed.
WEEKEND = {4, 5}

TUESDAY = 1


def _next_two(weekday):
    def days(now, hour):
        """The first two of that weekday whose `hour` is still ahead: people mean either one by "next"."""
        first = (weekday - now.weekday()) % 7
        if first == 0 and now.hour >= hour:
            first = 7
        return [first, first + 7]

    return days


# A date as a caller says it → (the days ahead it can mean, the hour).
PHRASES = {
    "next tuesday evening around six": (_next_two(TUESDAY), 18),
    "the day after tomorrow in the morning around ten": (lambda now, hour: [2], 10),
}


def possible_slots(phrase: str, now: datetime.datetime) -> list[datetime.datetime]:
    """Every start time `phrase` can mean when said at `now`, earliest first, in now's time zone."""
    days, hour = PHRASES[phrase]
    return [datetime.datetime.combine(now.date() + datetime.timedelta(days=ahead), datetime.time(hour),
                                      tzinfo=now.tzinfo) for ahead in days(now, hour)]


def test_slot(today: datetime.date, taken=frozenset()) -> datetime.datetime:
    """10:00 on the first working day at least 3 days after `today` whose 10:00 isn't in `taken`."""
    day = today + datetime.timedelta(days=3)
    while True:
        slot = datetime.datetime.combine(day, datetime.time(10), tzinfo=TIMEZONE)
        if day.weekday() not in WEEKEND and slot not in taken:
            return slot
        day += datetime.timedelta(days=1)


test_slot.__test__ = False  # not a pytest test, despite its name
