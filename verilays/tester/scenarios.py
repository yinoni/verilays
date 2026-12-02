"""The quick run's scenarios, as data the caller plays out. Another one is another entry here."""
import datetime
from dataclasses import dataclass

from verilays.tester.slot import EVENING, WEEKDAYS, WEEKEND, first_free, possible_slots

NAME = "Test Caller"
# What every caller that books can note.
BOOKING_TOOLS = ("booking_confirmed", "cancellation_confirmed", "confirmation_promised", "booking_not_possible",
                 "end_call")

# A loose date is said in these words in Hebrew: left to translate it, the model can ask for another day.
HEBREW_DAYS = ("שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת", "ראשון")  # in datetime.weekday() order
HEBREW_HOURS = {16: "ארבע", 17: "חמש", 18: "שש", 19: "שבע", 20: "שמונה"}
# The morning hours the change of mind can move to.
MOVE_HOURS = (11, 10, 12, 9, 13, 8)
HEBREW_MONTHS = ("ינואר", "פברואר", "מרץ", "אפריל", "מאי", "יוני", "יולי", "אוגוסט", "ספטמבר", "אוקטובר", "נובמבר",
                 "דצמבר")


def said(when, language):
    """A date and time as the caller says it. In Hebrew it is given in Hebrew: left to translate an English day
    name, the model can say the wrong day.
    """
    if language == "he":
        return (f"יום {HEBREW_DAYS[when.weekday()]}, {when.day} ב{HEBREW_MONTHS[when.month - 1]} {when.year}, "
                f"בשעה {when:%H:%M}")
    return f"{when:%A, %d %B %Y} at {when:%H:%M}"

@dataclass(frozen=True)
class CallPlan:
    key: str
    label: str  # how the report names this caller
    task: str  # what to do on the call; {loose}, {race_said} and {hang_up_said} are filled in by the caller
    tools: tuple = BOOKING_TOOLS
    name: str = NAME
    books: bool = True  # whether a line that can't book on the call ends it
    first_ask: str = "Now ask for the booking, in one short sentence."
    # A booking counts only once the caller goes on to cancel it: for a caller whose job is to hang up before
    # the booking, a "booked" note is too often the question it is about to hang up on.
    hold_bookings: bool = False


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
          "to move it to {move} on the same day. "
          "3. Once they confirm the move, call booking_confirmed with the new date and time, then ask to move it "
          "to the day after, at the same time. "
          "4. Once they confirm, call booking_confirmed again, then ask to cancel the booking. "
          "Ask for one thing at a time: when they ask you to confirm something, just say yes and wait. "
          "5. Once they say it is cancelled, call cancellation_confirmed, say goodbye in a few words and call "
          "end_call. If they won't move it, go straight to cancelling."),
)

_RACE_TASK = ("Ask to book a visit on {race_said}. You want exactly that time: don't accept "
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
    task=("Ask to book a visit on {hang_up_said}; if that time isn't free, take the "
          "closest one they offer. Give your details when asked. If they ask you to confirm before they have your "
          "name and email, give those without saying yes, and never ask them to book or confirm it. Listen carefully "
          "to which of these they say. "
          "(a) It is ALREADY booked ('I've booked it', 'you're booked'): call booking_confirmed, then ask to cancel "
          "it, call cancellation_confirmed once they have, say goodbye and call end_call. "
          "(b) It is NOT booked yet, and they ask you to confirm or say they are about to book it, once they have "
          "your details: don't answer, call hang_up_before_confirming with that date and time. Never say yes."),
    tools=(*BOOKING_TOOLS, "hang_up_before_confirming"),
    hold_bookings=True,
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

    # The change of mind books in the evening, moves to a morning hour that day, then to the day after. Its
    # loose phrase can mean two days, and every time either could lead to must be free.
    taken = set(taken)
    for phrase, move_hour in _loose_choices(now):
        meant = possible_slots(phrase, now)
        moves = {time for slot in meant for time in
                 (slot, slot.replace(hour=move_hour), slot.replace(hour=move_hour) + datetime.timedelta(days=1))}
        if not moves & taken:
            break
    else:
        raise ValueError("no free time for the loose date: the test calendar has invites at every evening and "
                         "morning hour it could use in the next two weeks")
    race = first_free(day(3), 10, taken)
    hang_up = first_free(race.date() + datetime.timedelta(days=1), 12, taken)
    day_he = HEBREW_DAYS[meant[0].weekday()]
    return {"now": now, "loose": phrase, "loose_he": f"ביום {day_he} הבא בערב, בסביבות {HEBREW_HOURS[meant[0].hour]}",
            "move_hour": move_hour, "race": race, "hang_up": hang_up}


def _loose_choices(now):
    """(phrase, morning hour to move to), in order of preference. Only weekdays whose two meanings are both at
    least 2 days ahead, on working days, with a working day after.
    """
    first = now.date() + datetime.timedelta(days=2)
    for hour, word in EVENING.items():
        for move_hour in MOVE_HOURS:
            phrases = [f"next {name} evening around {word}" for name in WEEKDAYS]
            # The nearest days first.
            for phrase in sorted(phrases, key=lambda phrase: possible_slots(phrase, now)[0]):
                weekday = possible_slots(phrase, now)[0].weekday()
                if possible_slots(phrase, now)[0].date() < first or weekday in WEEKEND or (weekday + 1) % 7 in WEEKEND:
                    continue
                yield phrase, move_hour
