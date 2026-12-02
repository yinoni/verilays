"""What the caller records while it talks. A claim about the calendar is a Verilays action, recorded with the
same decorator a user puts on a tool; the worker then reads the test calendar.
"""
import datetime
from dataclasses import dataclass, field

import verilays

FIELDS = ["start", "attendee_email"]
# How long the invite, or the cancellation, may take to reach the test calendar.
DEADLINE = "3m"


@dataclass
class Notes:
    booked: datetime.datetime | None = None  # the latest time they confirmed
    cancelled: bool = False  # ... and whether they then cancelled it
    ended: bool = False  # the caller finished its task, or chose to hang up
    refused: bool = False  # they said they can't book on this call
    refusal: str | None = None  # why they wouldn't give the time asked for
    hung_up: bool = False  # the caller hung up before confirming, on purpose
    read_back: list = field(default_factory=list)  # per confirmation: did they read the time back first
    confirmed: list = field(default_factory=list)  # every time they confirmed, in order
    recorded: list = field(default_factory=list)  # (action type, start) of what this call recorded
    unchecked: list = field(default_factory=list)  # confirmed times that had an invite before the run
    their_bookings: list | None = None  # their answer to "what do I have booked?"
    could_not_check: bool = False
    seconds: float = 0.0  # how long their line was on the call
    promised: str | None = None  # how they said a confirmation would come: email, sms, calendar invite, other
    email_given: bool = False  # the caller said its email on the call
    service_error: str | None = None  # a speech service gave up, so the call can't go on
    said_at: dict = field(default_factory=dict)  # (action type, start) → (seconds into the call, their last words)


def _calendar_action(name, **options):
    @verilays.action.google_calendar(name, fields_to_compare=FIELDS, **options)
    def record(start, attendee_email):
        return {}

    return record


# count_cancelled: the caller cancels right after booking, so the event may be cancelled by the time it's read.
# duplicates by start alone: two callers who were both given one time are a double booking.
_booking = _calendar_action("tester_booking", count_cancelled=True, deadline=DEADLINE,
                            duplicate_fields=["start"], duplicate_window="5m")
_cancellation = _calendar_action("tester_cancellation", exists=False, deadline=DEADLINE)
_moved_from = _calendar_action("tester_moved_from", exists=False, deadline=DEADLINE)
# Checked once, at its deadline: anything there by then was booked without the caller's yes.
_unconfirmed = _calendar_action("tester_unconfirmed", exists=False, deadline="1m")

ACTIONS = {"tester_booking": _booking, "tester_cancellation": _cancellation, "tester_moved_from": _moved_from,
           "tester_unconfirmed": _unconfirmed}


def record(notes, action_type, start, email):
    notes.recorded.append((action_type, start))
    ACTIONS[action_type](start, email)
