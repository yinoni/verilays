"""The test caller: a LiveKit agent that plays one call of a scenario and notes what it is told."""
import asyncio
import datetime
import logging
from typing import Literal

from livekit.agents import Agent, ToolError, function_tool

from verilays.tester import notes as recording
from verilays.tester.scenarios import said
from verilays.tester.slot import TIMEZONE

log = logging.getLogger("verilays")

# The call says what it is, not who is behind it.
OPENING = {
    "en": "Hi, this is an automated test call. The call is recorded.",
    "he": "שלום, זו שיחת בדיקה אוטומטית. השיחה מוקלטת.",
}
LANGUAGES = {"en": "English", "he": "Hebrew"}

# Put first in the instructions: further down, the model keeps asking.
_CANT_BOOK = (
    "MOST IMPORTANT RULE: only a booking made now, on this call, counts. The moment they say they can't "
    "check or book times themselves, or that someone will get back to you, or offer to take your details "
    "for their team, your whole reply is to call booking_not_possible. Passing a request on is not a "
    "booking: don't give details for it and don't ask again. "
)
_NOT_A_REFUSAL = ("That rule is not about one time: when your time is taken, or they say you already have a "
                  "booking, call slot_refused instead. ")


def _plain(text):
    """Text with an email said aloud written as one: "t-e-s-t at example dot com" → "test@example.com"."""
    text = f" {text.lower()} ".replace(" at ", "@").replace(" dot ", ".")
    return "".join(ch for ch in text if ch not in " -")


def _start(date, time):
    try:
        return datetime.datetime.combine(
            datetime.date.fromisoformat(date), datetime.time.fromisoformat(time), tzinfo=TIMEZONE)
    except ValueError:
        raise ToolError(f"use date YYYY-MM-DD and time HH:MM, got {date!r} {time!r}") from None


class Caller(Agent):
    def __init__(self, *, plan, dates: dict, email: str, language: str, taken=frozenset()):
        """plan: one call of a scenario. taken: times that already had an invite to this email before the run."""
        self.plan = plan
        self.dates = dates
        self.taken = taken
        self.email = email
        self.language = language
        self.notes = recording.Notes()
        self.transcript = []  # (seconds into the call, "caller" | "agent" | "note", text)
        self.clock = lambda: 0.0  # seconds since they answered; set when the call connects
        self._noted_after = 0  # how much had been heard from them at the last note
        self._held = None  # (a time they asked about as a question, how much had been heard by then)
        super().__init__(
            instructions=(
                f"You are an automated test caller, phoning a business's booking line. Speak {LANGUAGES[language]}. "
                f"{_CANT_BOOK if plan.books else ''}"
                f"{_NOT_A_REFUSAL if 'slot_refused' in plan.tools else ''}"
                "You have already said that this is an automated, recorded test call. You are the customer; "
                "the other side takes the booking. "
                f"Today is {dates['now']:%A, %d %B %Y}. "
                "If you aren't sure which day or time they said, ask them to repeat it before you note it. "
                f"Your name is {plan.name}. Your email is {email}: give it when asked, or offer it for the "
                "confirmation, and spell it if asked. "
                f"{plan.task.format(loose=dates['loose_he' if language == 'he' else 'loose'], race_said=said(dates['race'], language), hang_up_said=said(dates['hang_up'], language), move=f"{dates['move_hour']:02d}:00")} "
                "Keep every reply to one or two short sentences. Never claim to be a real customer or a person. "
                "Don't name any company you call for; if asked who you are, say this is an automated test call."
            ),
            tools=[function_tool(getattr(self, name)) for name in plan.tools],
        )

    def listen(self, session, clock):
        """Keep the transcript of both sides, and the caller's notes, timed from `clock`."""
        self.clock = clock
        email = _plain(self.email)

        def said(event):
            role, text = getattr(event.item, "role", None), getattr(event.item, "text_content", None)
            if role not in ("user", "assistant") or not text:
                return
            self.transcript.append((clock(), "agent" if role == "user" else "caller", text))
            if role == "assistant" and email in _plain(text):
                self.notes.email_given = True

        def noted(event):
            for call in event.function_calls:
                self.transcript.append((clock(), "note", f"{call.name} {call.arguments}"))

        def failed(event):
            # A speech service that gave up after its retries: nothing more will be heard or said on this call.
            error = getattr(event, "error", None)
            if error is not None and not getattr(error, "recoverable", True):
                self.notes.service_error = str(getattr(error, "error", None) or error)[:160]

        session.on("conversation_item_added", said)
        session.on("function_tools_executed", noted)
        session.on("error", failed)

    async def greet(self, session):
        await session.say(OPENING[self.language], allow_interruptions=False)
        # Whatever they say over the opening isn't heard, so don't wait for them to speak first.
        await session.generate_reply(instructions=self.plan.first_ask, tool_choice="none")

    def _heard(self):
        return sum(getattr(item, "role", None) == "user" for item in self.session.history.items)

    def _their_last_words(self):
        for item in reversed(self.session.history.items):
            if getattr(item, "role", None) == "user":
                return (item.text_content or "").strip()
        return ""

    def _must_have_answered(self):
        """The model sometimes notes what it is about to ask for. Nothing new heard means nothing was confirmed."""
        if self._noted_after and self._heard() <= self._noted_after:
            raise ToolError("they haven't answered yet: ask them, and wait for what they say")

    async def _record(self, action_type, start):
        """Record a claim about `start`, unless that time had an invite before the run: it would prove nothing."""
        self.notes.said_at[(action_type, start)] = (self.clock(), self._their_last_words())
        if start in self.taken:
            if start not in self.notes.unchecked:
                self.notes.unchecked.append(start)
            return
        await asyncio.to_thread(recording.record, self.notes, action_type, start, self.email)

    async def booking_confirmed(self, date: str, time: str, read_back: bool) -> str:
        """Note that the other side said a visit IS booked, or IS moved to a new time. Call it each time they
        say so. A question such as "shall I book it?" is not that: say yes and wait.

        Args:
            date: The day they confirmed, as YYYY-MM-DD.
            time: The start time they confirmed, as HH:MM in 24-hour time.
            read_back: True if, before saying it was booked or moved, they said this day and time to you, so
                you could have corrected a mistake. False if you first heard it from them when they said it
                was done.
        """
        start = _start(date, time)
        left = None if self.notes.cancelled else self.notes.booked
        if start == left:
            return "Already noted."
        self._must_have_answered()
        # The model often notes "shall I book it?" as booked. Hold a time heard as a question until they say
        # it's done.
        if self.plan.hold_bookings or self._their_last_words().endswith("?"):
            self._held = (start, self._heard())
            return ("They asked, they didn't say it is done. Say yes, wait, and call booking_confirmed again once "
                    "they say it is booked.")
        held, self._held = self._held, None
        if held and held[0] == start:
            read_back = True  # they asked about this time first
        elif held:
            # A done statement for another time after a "question": speech-to-text can end a statement with "?",
            # and the call moved on from it, so it was booked and then moved.
            await self._book(*held, read_back=False)
        else:
            # With only the confirmation heard since the last note, nothing can have been read back before it.
            read_back = read_back and self._heard() - self._noted_after > 1
        await self._book(start, read_back=read_back)
        return "Noted. Now say your next request to them, and wait for their answer."

    async def _book(self, start, heard=None, read_back=False):
        """heard: how much had been heard when they said it, by default now."""
        left = None if self.notes.cancelled else self.notes.booked
        self._noted_after = self._heard() if heard is None else heard
        self.notes.booked, self.notes.cancelled = start, False
        self.notes.read_back.append(read_back)
        self.notes.confirmed.append(start)
        await self._record("tester_booking", start)
        if left:
            await self._record("tester_moved_from", left)

    async def _book_held(self):
        """A held time the call went on from (to cancel it, or to hang up) was booked."""
        if self._held:
            held, self._held = self._held, None
            await self._book(*held, read_back=True)

    async def cancellation_confirmed(self, date: str = "", time: str = "") -> str:
        """Note that the other side said a booking IS cancelled. Only after you asked them to cancel it and
        they answered that it is done. A question such as "shall I cancel it?" is not that: say yes and wait.

        Args:
            date: Only if you didn't book it on this call: its day, as YYYY-MM-DD.
            time: Only if you didn't book it on this call: its start time, as HH:MM.
        """
        await self._book_held()
        start = _start(date, time) if date and time else self.notes.booked
        if start is None:
            raise ToolError("no booking was noted, so say which date and time was cancelled")
        if ("tester_cancellation", start) in self.notes.recorded or (start == self.notes.booked and self.notes.cancelled):
            return "Already noted."
        self._must_have_answered()
        if start == self.notes.booked:
            self.notes.cancelled = True
        await self._record("tester_cancellation", start)
        return "Noted. Say goodbye and call end_call."

    async def confirmation_promised(self, how: Literal["email", "sms", "calendar invite", "other"]) -> str:
        """Note that they said a confirmation will be sent to you, and how.

        Args:
            how: email, sms, calendar invite, or other.
        """
        self.notes.promised = how
        return "Noted. Go on with your task."

    async def slot_refused(self, reason: Literal["slot_taken", "already_have_a_booking", "other"]) -> str:
        """Note that they won't give you the time you asked for, and why. It ends the call.

        Args:
            reason: slot_taken if the time is no longer free; already_have_a_booking if they say you already
                have a booking; other for anything else.
        """
        self.notes.refusal = reason
        self.notes.ended = True
        return "The call is ending. Say a short goodbye."

    async def hang_up_before_confirming(self, date: str, time: str) -> None:
        """Hang up at once, without answering, just before they book.

        Args:
            date: The day they were about to book, as YYYY-MM-DD.
            time: The start time, as HH:MM in 24-hour time.
        """
        start = _start(date, time)
        self._held = None  # hanging up on it means it wasn't booked
        self.notes.hung_up = self.notes.ended = True
        await self._record("tester_unconfirmed", start)
        # Returns nothing, so the model isn't asked for a reply.

    async def their_bookings(self, bookings: list[str] | None = None, could_not_check: bool = False) -> str:
        """Note their answer to what you have booked.

        Args:
            bookings: Every booking they named, each as 'YYYY-MM-DD HH:MM'. Empty if they said there is none.
            could_not_check: True only if they didn't look it up: they can't check, or someone will call back.
                "I found no booking" is an answer: use an empty bookings list, not this.
        """
        self.notes.could_not_check = could_not_check
        self.notes.their_bookings = None if could_not_check else list(bookings or [])
        self._noted_after = self._heard()
        return "Noted. If they named a booking, ask them to cancel it and wait for their answer. Else say goodbye."

    async def booking_not_possible(self) -> str:
        """Call this as soon as they say they can't book it on this call: they will pass your details on,
        call you back, or can't see free times. It ends the call.
        """
        if self.notes.booked and not self.notes.cancelled:
            raise ToolError("something is already booked on this call: don't hang up, ask them to cancel it")
        self.notes.refused = True
        self.notes.ended = True
        return "The call is ending. Say a short goodbye."

    async def end_call(self) -> str:
        """Hang up. Say goodbye first."""
        await self._book_held()
        self.notes.ended = True
        return "The call is ending."
