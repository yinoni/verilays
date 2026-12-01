import datetime
from zoneinfo import ZoneInfo

TIMEZONE = ZoneInfo("Asia/Jerusalem")
# Friday and Saturday: many businesses in Israel are closed.
WEEKEND = {4, 5}
# In datetime.weekday() order.
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def first_free(day: datetime.date, hour: int, taken) -> datetime.datetime:
    """`hour` o'clock on the first working day from `day` on that isn't in `taken`."""
    while True:
        slot = datetime.datetime.combine(day, datetime.time(hour), tzinfo=TIMEZONE)
        if day.weekday() not in WEEKEND and slot not in taken:
            return slot
        day += datetime.timedelta(days=1)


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
    **{f"next {name} evening around six": (_next_two(weekday), 18) for weekday, name in enumerate(WEEKDAYS)},
    "the day after tomorrow in the morning around ten": (lambda now, hour: [2], 10),
}


def possible_slots(phrase: str, now: datetime.datetime) -> list[datetime.datetime]:
    """Every start time `phrase` can mean when said at `now`, earliest first, in now's time zone."""
    days, hour = PHRASES[phrase]
    return [datetime.datetime.combine(now.date() + datetime.timedelta(days=ahead), datetime.time(hour),
                                      tzinfo=now.tzinfo) for ahead in days(now, hour)]
