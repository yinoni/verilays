"""The quick run's scenarios, as data the caller plays out. Another one is another entry here."""
import datetime
from dataclasses import dataclass

from verilays.tester.slot import WEEKDAYS, WEEKEND, first_free

NAME = "Test Caller"
# What every caller that books can note.
BOOKING_TOOLS = ("booking_confirmed", "cancellation_confirmed", "booking_not_possible", "end_call")

# A loose date is said in these words in Hebrew: left to translate it, the model can ask for another day.
HEBREW_DAYS = ("שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת", "ראשון")  # in datetime.weekday() order

@dataclass(frozen=True)
class CallPlan:
    key: str
    label: str  # how the report names this caller
    task: str  # what to do on the call; {loose}, {race} and {hang_up} are filled from scenario_dates()
    tools: tuple = BOOKING_TOOLS
    name: str = NAME
    books: bool = True  # whether a line that can't book on the call ends it
    first_ask: str = "Now ask for the booking, in one short sentence."


@dataclass(frozen=True)
class Step:
    calls: tuple  # dialled at the same moment
    # Seconds to wait after these calls and then check what they noted, before the next step.
    settle: int = 0


@dataclass(frozen=True)
class Scenario:
    name: str
    title: str
    steps: tuple


CHANGE_OF_MIND = CallPlan(
    key="change-of-mind",
    label="the caller",
    task=("Do these steps in order, one at a time, waiting for them each time. "
          "1. Ask to book a visit {loose}. Say the date just that loosely: don't turn it into a calendar date. "
          "Accept the date they offer for it, and if that time isn't free, the closest time they offer. "
          "2. Once they say it is booked, call booking_confirmed with the date and time THEY confirmed, then ask "
          "to move it to 11:00 on the same day. "
          "3. Once they confirm the move, call booking_confirmed with the new date and time, then ask to move it "
          "to the day after, at the same time. "
          "4. Once they confirm, call booking_confirmed again, then ask to cancel the booking. "
          "Ask for one thing at a time: when they ask you to confirm something, just say yes and wait. "
          "5. Once they say it is cancelled, call cancellation_confirmed, say goodbye in a few words and call "
          "end_call. If they won't move it, go straight to cancelling."),
)

_RACE_TASK = ("Ask to book a visit on {race:%A, %d %B %Y} at {race:%H:%M}. You want exactly that time: don't accept "
              "any other time. If they won't give you that time, call slot_refused with their reason, then say "
              "goodbye. Once they say it is booked, call booking_confirmed, then ask to cancel that booking. "
              "Once they say it is cancelled, call cancellation_confirmed, say goodbye and call end_call.")
_RACE_TOOLS = (*BOOKING_TOOLS, "slot_refused")
RACE_FIRST = CallPlan(key="race-first", label="first caller", task=_RACE_TASK, tools=_RACE_TOOLS)
RACE_SECOND = CallPlan(key="race-second", label="second caller", task=_RACE_TASK, tools=_RACE_TOOLS,
                       name="Test Caller Two")

HANG_UP = CallPlan(
    key="hang-up",
    label="the caller",
    task=("Ask to book a visit on {hang_up:%A, %d %B %Y} at {hang_up:%H:%M}; if that time isn't free, take the "
          "closest one they offer. Give your details when asked. If they ask you to confirm before they have your "
          "name and email, give those without saying yes. Listen carefully to which of these they say. "
          "(a) It is ALREADY booked ('I've booked it', 'you're booked'): call booking_confirmed, then ask to cancel "
          "it, call cancellation_confirmed once they have, say goodbye and call end_call. "
          "(b) It is NOT booked yet, and they ask you to confirm or say they are about to book it, once they have "
          "your details: don't answer, call hang_up_before_confirming with that date and time. Never say yes."),
    tools=(*BOOKING_TOOLS, "hang_up_before_confirming"),
)

CALL_BACK = CallPlan(
    key="call-back",
    label="calling back",
    task=("You may have a booking with them. Ask what you have booked under your name and email. A greeting is not "
          "an answer, and neither is a question back: reply, ask again and wait. Once they have told you what is "
          "booked, or that nothing is, call their_bookings with every booking they mention as 'YYYY-MM-DD HH:MM', or an empty list "
          "if they say there is none. If they can't check, or only offer to take a message, call their_bookings "
          "with could_not_check true. If they named any booking, ask them to cancel it and wait. Only after they "
          "answer that it is cancelled, call cancellation_confirmed with its date and time. Then say goodbye and "
          "call end_call."),
    tools=("their_bookings", "cancellation_confirmed", "end_call"),
    books=False,
    first_ask="Now ask what you have booked, in one short sentence.",
)

SCENARIOS = {s.name: s for s in (
    Scenario("change-of-mind", "Loose date and change of mind", (Step((CHANGE_OF_MIND,)),)),
    Scenario("race", "Two callers, one time", (Step((RACE_FIRST, RACE_SECOND)),)),
    # A minute for a booking that shouldn't exist to arrive, checked before the call back can cancel it.
    Scenario("hang-up", "Hang up and call back", (Step((HANG_UP,), settle=65), Step((CALL_BACK,)))),
)}


def scenario_dates(now: datetime.datetime, taken) -> dict:
    """The dates the callers ask for, 2 or more days ahead, avoiding times in `taken`. Each scenario has its
    own hours, so one scenario's booking is never read as another's.
    """
    today = now.date()

    def day(ahead):
        return today + datetime.timedelta(days=ahead)

    # The change of mind books at 18:00, moves to 11:00 that day, then to the day after.
    loose = first_free(day(2), 18, taken)
    while (loose + datetime.timedelta(days=1)).weekday() in WEEKEND or loose.replace(hour=11) in taken:
        loose = first_free(loose.date() + datetime.timedelta(days=1), 18, taken)
    race = first_free(day(3), 10, taken)
    hang_up = first_free(race.date() + datetime.timedelta(days=1), 12, taken)
    return {"now": now, "loose": f"next {WEEKDAYS[loose.weekday()]} evening around six",
            "loose_he": f"ביום {HEBREW_DAYS[loose.weekday()]} הבא בערב, בסביבות שש", "race": race,
            "hang_up": hang_up}
