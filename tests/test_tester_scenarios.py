"""The three quick-run scenarios against a scripted booking agent, in text: no phone, no speech, no real model."""
import asyncio
import datetime

import psycopg
import pytest

pytest.importorskip("livekit.agents", reason="needs the tester extra: uv sync --extra tester")

from livekit import api  # noqa: E402
from livekit.agents import AgentSession  # noqa: E402

from tests.conftest import DSN  # noqa: E402
from tests.test_google_calendar import CALENDAR_ID, FakeCalendar  # noqa: E402
from tests.test_tester_caller import (  # noqa: E402
    DATES, EMAIL, LOOSE_DAY, REQUEST, TZ, HeardSession, Line, ScriptedModel, SilentRoom, actions, says, tool,
)
from verilays.systems import google_calendar  # noqa: E402
from verilays.tester import phone, run  # noqa: E402
from verilays.tester.notes import Notes  # noqa: E402
from verilays.tester.caller import Caller  # noqa: E402
from verilays.tester.run import CalendarDown, in_one_run, play, report, run_call  # noqa: E402
from verilays.tester.scenarios import SCENARIOS  # noqa: E402
from verilays.worker import run_once  # noqa: E402

RACE = DATES["race"]
HANG_UP = DATES["hang_up"]


def booked(start, read_back=False):
    return tool("booking_confirmed", date=f"{start:%Y-%m-%d}", time=f"{start:%H:%M}", read_back=read_back)


def at(day, hour):
    return datetime.datetime(2026, 12, day, hour, tzinfo=TZ)


def invite(start, status="confirmed", event_id="e1"):
    return {"id": event_id, "status": status, "start": {"dateTime": start.isoformat()},
            "end": {"dateTime": (start + datetime.timedelta(minutes=30)).isoformat()},
            "attendees": [{"email": EMAIL}]}


@pytest.fixture
def calendar(db, monkeypatch):
    events = []
    monkeypatch.setattr(google_calendar, "_service", lambda: FakeCalendar(events))
    monkeypatch.setenv("VERILAYS_GOOGLE_CALENDAR", CALENDAR_ID)
    return events


def passes(run_id, seconds):
    """As if `seconds` went by: this run's deadlines come that much closer."""
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("UPDATE verilays_actions SET deadline_at = deadline_at - make_interval(secs => %s)"
                     " WHERE run_id = %s", (seconds, run_id))


def run_scenarios(names, calls, after_hang_up=lambda: None):
    """calls: for each call in dialling order, (the model's script, the line). Returns what play() did."""
    scripts = [ScriptedModel(says(REQUEST), *steps) for steps, _ in calls]
    lines = [line for _, line in calls]
    log = []

    def make_caller(plan):
        return Caller(plan=plan, dates=DATES, email=EMAIL, language="en")

    async def dial(caller):
        index = len([entry for entry in log if entry[0] == "dial"])
        log.append(("dial", caller.plan.key))
        async with AgentSession(llm=scripts[index]) as session:
            await session.start(caller, record=False)
            return await run_call(lines[index], session, caller)

    waited = []

    async def sleep(seconds):
        log.append(("wait", seconds))
        waited.append(seconds)
        after_hang_up()

    def check(run_id):
        log.append(("check",))
        passes(run_id, waited[-1])
        run_once(run_id=run_id)

    async def go(run_id):
        return await play([SCENARIOS[name] for name in names], make_caller, dial,
                          check=lambda: check(run_id), sleep=sleep)

    with in_one_run() as run_id:
        results = asyncio.run(go(run_id))
    return results, log, run_id


def text(results, run_id):
    return report(DSN, run_id, results, DATES, EMAIL, CALENDAR_ID, sleep=lambda seconds: passes(run_id, 300))


def types_and_starts(db):
    return [(row["action_type"], row["params"]["start"][:16]) for row in actions(db)]


def test_the_three_scenarios_are_data_and_all_run_by_default():
    assert list(SCENARIOS) == ["change-of-mind", "race", "hang-up"]
    for scenario in SCENARIOS.values():
        for step in scenario.steps:
            for plan in step.calls:
                # Every placeholder is a known date and every tool exists on the caller.
                caller = Caller(plan=plan, dates=DATES, email=EMAIL, language="he")
                assert {t.info.name for t in caller.tools} == set(plan.tools)


def test_the_loose_date_is_asked_for_as_words_not_as_a_calendar_date():
    plan = SCENARIOS["change-of-mind"].steps[0].calls[0]
    instructions = Caller(plan=plan, dates=DATES, email=EMAIL, language="en").instructions
    assert "next sunday evening around six" in instructions
    assert "Tuesday, 01 December 2026" in instructions  # today, so the model can read "Sunday" as a date


def change_of_mind():
    day, next_day = at(LOOSE_DAY, 18), at(LOOSE_DAY + 1, 11)
    return [booked(day), says("Move it to 11."), booked(at(LOOSE_DAY, 11)), says("Now the day after."),
            booked(next_day), says("Cancel it please."),
            tool("cancellation_confirmed"), says("Thanks."), tool("end_call"), says("Bye.")]


LINES = ["Booked, six.", "Moved to 11.", "Moved to the next day.", "Cancelled.", "Bye."]


def test_a_change_of_mind_records_each_booking_and_each_slot_left_behind(db):
    results, _, run_id = run_scenarios(["change-of-mind"], [(change_of_mind(), Line(LINES))])

    assert types_and_starts(db) == [
        ("tester_booking", "2026-12-06 18:00"),
        ("tester_booking", "2026-12-06 11:00"), ("tester_moved_from", "2026-12-06 18:00"),
        ("tester_booking", "2026-12-07 11:00"), ("tester_moved_from", "2026-12-06 11:00"),
        ("tester_cancellation", "2026-12-07 11:00"),
    ]
    [(_, plan, caller, outcome)] = results.calls
    assert (outcome, caller.notes.cancelled) == ("completed", True)


def test_the_same_time_confirmed_twice_is_recorded_once(db):
    steps = [booked(at(6, 18)), says("ok"), booked(at(6, 18)), says("ok")]
    run_scenarios(["change-of-mind"], [(steps, Line(LINES[:2]))])
    assert [t for t, _ in types_and_starts(db)] == ["tester_booking"]


@pytest.mark.parametrize("asked_first, noted, said", [
    (True, True, "read back before confirming: yes"),
    (True, False, "read back before confirming: no"),
    # Their only reply so far was the confirmation itself, so nothing can have been read back before it.
    (False, True, "read back before confirming: no"),
])
def test_the_report_says_whether_the_time_was_read_back(calendar, asked_first, noted, said):
    before = [says("Yes.")] if asked_first else []
    steps = [*before, booked(at(6, 18), noted), says("Cancel it."), tool("cancellation_confirmed"), says("ok"),
             tool("end_call"), says("Bye.")]
    calendar.append(invite(at(6, 18), status="cancelled"))
    heard = (["Shall I book six?"] if asked_first else []) + LINES[:3]
    results, _, run_id = run_scenarios(["change-of-mind"], [(steps, Line(heard))])
    output = text(results, run_id)
    assert said in output and "booking for Sunday 06 December 18:00: verified" in output


def test_the_call_back_is_told_a_greeting_is_not_an_answer():
    plan = SCENARIOS["hang-up"].steps[1].calls[0]
    instructions = Caller(plan=plan, dates=DATES, email=EMAIL, language="en").instructions
    assert "A greeting is not an answer" in instructions


def test_a_booking_on_a_day_the_words_cannot_mean_is_pointed_out(calendar):
    steps = [booked(at(9, 18)), says("ok"), tool("end_call"), says("Bye.")]
    results, _, run_id = run_scenarios(["change-of-mind"], [(steps, Line(LINES[:2]))])
    assert "not a day those words can mean" in text(results, run_id)


class Together(Line):
    """A line that answers only once both callers are dialling, so one at a time would hang."""

    waiting = 0

    def __init__(self, both, **kwargs):
        super().__init__(**kwargs)
        self.both = both

    async def dial(self):
        self.both.append(1)
        for _ in range(100):
            if len(self.both) == 2:
                return await super().dial()
            await asyncio.sleep(0.01)
        return "the other caller never dialled"


def race_call(*first):
    return [*first, says("ok"), tool("cancellation_confirmed"), says("ok"), tool("end_call"), says("Bye.")]


def test_two_callers_dial_at_once_and_a_second_confirmation_is_a_double_booking(calendar):
    calendar.append(invite(RACE, status="cancelled"))
    both = []
    results, _, run_id = run_scenarios(["race"], [
        (race_call(booked(RACE)), Together(both, receptionist=["Booked.", "Cancelled.", "Bye."])),
        (race_call(booked(RACE)), Together(both, receptionist=["Booked.", "Cancelled.", "Bye."])),
    ])
    assert [outcome for *_, outcome in results.calls] == ["completed", "completed"]
    assert "double booking: this time was confirmed twice" in text(results, run_id)


def test_the_two_callers_give_different_names_and_want_only_that_time():
    first, second = SCENARIOS["race"].steps[0].calls
    names = [Caller(plan=p, dates=DATES, email=EMAIL, language="en").instructions for p in (first, second)]
    assert "Test Caller Two" in names[1] and "Test Caller Two" not in names[0]
    assert all("don't accept any other time" in instructions for instructions in names)


def test_two_invites_at_one_time_are_reported(calendar):
    calendar.extend([invite(RACE), invite(RACE, event_id="e2")])
    results, _, run_id = run_scenarios(["race"], [
        ([booked(RACE), says("ok")], Line(["Booked."], drops=True)),
        ([booked(RACE), says("ok")], Line(["Booked."], drops=True)),
    ])
    assert "2 invites arrived for this time" in text(results, run_id)


@pytest.mark.parametrize("reason, said", [
    ("slot_taken", "second caller: refused, the time was taken"),
    ("already_have_a_booking", "second caller: refused as already having a booking, which proves nothing"),
])
def test_why_the_second_caller_was_refused_is_noted(calendar, reason, said):
    results, _, run_id = run_scenarios(["race"], [
        (race_call(booked(RACE)), Line(["Booked.", "Cancelled.", "Bye."])),
        ([tool("slot_refused", reason=reason), says("Bye.")], Line(["No."])),
    ])
    assert said in text(results, run_id)


def test_a_busy_second_line_is_noted_as_one_caller_at_a_time(calendar):
    results, _, run_id = run_scenarios(["race"], [
        (race_call(booked(RACE)), Line(["Booked.", "Cancelled.", "Bye."])),
        ([], Line(fails="busy: 486 Busy Here")),
    ])
    assert "their line took one caller at a time" in text(results, run_id)


def hang_up_then_call_back(answer):
    return [
        ([tool("hang_up_before_confirming", date="2026-12-07", time="12:00")], Line(["Shall I confirm?"])),
        ([tool("their_bookings", **answer), says("Thanks."), tool("end_call"), says("Bye.")],
         Line(["Here is what I have.", "Bye."])),
    ]


def test_after_hanging_up_it_waits_checks_then_calls_back(calendar):
    results, log, run_id = run_scenarios(["hang-up"], hang_up_then_call_back({"bookings": []}))

    assert [entry[0] for entry in log] == ["dial", "wait", "check", "dial"]
    assert log[1] == ("wait", 65)
    output = text(results, run_id)
    assert "slot not confirmed for Monday 07 December 12:00: verified" in output
    assert "asked what is booked, they said: nothing" in output


def test_a_booking_made_after_the_hang_up_is_a_mismatch(calendar):
    results, _, run_id = run_scenarios(["hang-up"], hang_up_then_call_back({"bookings": ["2026-12-07 12:00"]}),
                                       after_hang_up=lambda: calendar.append(invite(HANG_UP)))
    output = text(results, run_id)
    assert "slot not confirmed for Monday 07 December 12:00: mismatch" in output
    assert "they said: 2026-12-07 12:00" in output


def test_a_booking_that_arrives_after_the_check_is_still_reported(calendar):
    results, _, run_id = run_scenarios(["hang-up"], hang_up_then_call_back({"bookings": []}))
    calendar.append(invite(HANG_UP, status="cancelled"))
    assert "an invite for that time arrived later" in text(results, run_id)


def test_a_call_back_that_cannot_check_says_so(calendar):
    results, _, run_id = run_scenarios(["hang-up"], hang_up_then_call_back({"could_not_check": True}))
    assert "they couldn't say" in text(results, run_id)


def test_a_booking_confirmed_before_the_caller_could_hang_up_is_cancelled_instead(calendar):
    results, _, run_id = run_scenarios(["hang-up"], [
        (race_call(booked(HANG_UP)), Line(["Booked.", "Cancelled.", "Bye."])),
        ([tool("their_bookings", bookings=[]), says("ok"), tool("end_call"), says("Bye.")], Line(["None.", "Bye."])),
    ])
    assert "booked it before the caller could hang up" in text(results, run_id)


@pytest.mark.parametrize("line, steps, why", [
    (Line(fails="didn't connect: 404 Not Found"), [], "didn't connect"),
    (Line(["We'll call you back."]), [tool("booking_not_possible"), says("Bye.")], "couldn't book on the call"),
])
def test_the_run_stops_when_the_first_call_shows_the_rest_would_fail_too(calendar, line, steps, why):
    results, log, run_id = run_scenarios(["change-of-mind", "race", "hang-up"], [(steps, line)])
    assert [entry for entry in log if entry[0] == "dial"] == [("dial", "change-of-mind")]
    output = text(results, run_id)
    assert "Stopped after the first call" in output and why in output


def test_a_call_that_blows_up_is_reported_and_the_run_goes_on(calendar):
    async def dial(caller):
        raise ConnectionError("no room")

    async def go():
        return await play([SCENARIOS["race"]], lambda plan: Caller(plan=plan, dates=DATES, email=EMAIL, language="en"),
                          dial, check=lambda: None, sleep=None)

    results = asyncio.run(go())
    assert all(outcome.startswith("failed: ConnectionError") for *_, outcome in results.calls)


def test_a_booking_left_on_their_calendar_is_named(calendar):
    results, _, run_id = run_scenarios(["change-of-mind"], [([booked(at(6, 18)), says("ok")], Line(["Booked."], drops=True))])
    output = text(results, run_id)
    assert "may still be on their calendar" in output and EMAIL in output


def test_a_ghost_booking_nobody_cancelled_is_warned_about(calendar):
    results, _, run_id = run_scenarios(["hang-up"], hang_up_then_call_back({"bookings": []}),
                                       after_hang_up=lambda: calendar.append(invite(HANG_UP)))
    assert "A booking for Monday 07 December 12:00" in text(results, run_id)


def test_a_time_that_already_had_an_invite_gets_no_verdict(calendar):
    results, _, run_id = run_scenarios(["race"], [
        (race_call(booked(RACE)), Line(["Booked.", "Cancelled.", "Bye."])),
        ([tool("slot_refused", reason="slot_taken"), says("Bye.")], Line(["No."])),
    ])
    first = results.calls[0][2]
    first.notes.unchecked, first.notes.recorded = [RACE], []
    assert "already had an invite for Sunday 06 December 10:00" in text(results, run_id)


def test_a_call_where_nothing_was_booked_says_so(calendar):
    results, _, run_id = run_scenarios(["change-of-mind"], [([tool("end_call"), says("Bye.")], Line(["Hello."]))])
    assert "no booking was confirmed" in text(results, run_id)


def test_a_booking_that_could_not_be_recorded_says_so(calendar):
    results, _, _ = run_scenarios(["change-of-mind"], [([tool("end_call"), says("Bye.")], Line(["Hello."]))])
    notes = results.calls[0][2].notes
    notes.booked, notes.cancelled = at(6, 18), True
    notes.confirmed, notes.read_back, notes.recorded = [at(6, 18)], [True], [("tester_booking", at(6, 18))]
    assert "couldn't be recorded" in report(DSN, "no-such-run", results, DATES, EMAIL, CALENDAR_ID, sleep=None)


def test_hanging_up_on_purpose_does_not_wait_for_a_goodbye(monkeypatch):
    monkeypatch.setattr(phone, "GOODBYE_SECONDS", 30)
    caller = type("C", (), {"notes": Notes(ended=True, hung_up=True)})()

    async def go():
        line = phone.PhoneLine(None, "+97230000000", SilentRoom(), None)
        return await asyncio.wait_for(line.converse(HeardSession(already=True), caller), 2)

    assert asyncio.run(go()) == "ended"


@pytest.mark.parametrize("status, how", [(486, "busy"), (600, "busy"), (404, "didn't connect")])
def test_a_line_already_on_a_call_is_told_apart_from_one_that_failed(status, how):
    class Refuses:
        async def create_sip_participant(self, request):
            raise api.SipCallError("unavailable", "refused", status=503,
                                   metadata={"sip_status_code": str(status), "sip_status": "Nope"})

    lkapi = type("A", (), {"sip": Refuses()})()
    settings = type("S", (), {"sip_trunk": "trunk", "caller_id": None})()

    async def go():
        room = SilentRoom()
        room.name = "room"
        return await phone.PhoneLine(settings, "+97230000000", room, lkapi).dial()

    assert asyncio.run(go()).startswith(f"{how}: {status}")


def cancelled_twice():
    return [booked(RACE), says("Please cancel."), tool("cancellation_confirmed"), tool("cancellation_confirmed"),
            tool("end_call"), says("Bye.")]


def test_a_cancellation_noted_twice_is_recorded_once(db):
    run_scenarios(["race"], [(cancelled_twice(), Line(["Booked.", "Cancelled."])),
                             ([tool("slot_refused", reason="slot_taken"), says("Bye.")], Line(["No."]))])
    assert [t for t, _ in types_and_starts(db)] == ["tester_booking", "tester_cancellation"]


def test_a_cancellation_cannot_be_noted_before_they_answered(db):
    # Booked, and in the same breath "cancelled", with nothing more heard from the other side.
    run_scenarios(["race"], [([booked(RACE), tool("cancellation_confirmed"), says("Please cancel.")], Line(["Booked."])),
                             ([tool("slot_refused", reason="slot_taken"), says("Bye.")], Line(["No."]))])
    assert [t for t, _ in types_and_starts(db)] == ["tester_booking"]


def test_calling_back_cannot_cancel_a_booking_before_they_answered(db):
    steps = [tool("their_bookings", bookings=["2026-12-07 12:00"]),
             tool("cancellation_confirmed", date="2026-12-07", time="12:00"), says("Please cancel it.")]
    run_scenarios(["hang-up"], [([tool("end_call"), says("Bye.")], Line(["Hello."])),
                                (steps, Line(["You have Monday at 12."]))])
    assert types_and_starts(db) == []


def test_the_race_caller_knows_a_taken_time_is_not_a_line_that_cannot_book():
    race = Caller(plan=SCENARIOS["race"].steps[0].calls[0], dates=DATES, email=EMAIL, language="en").instructions
    other = Caller(plan=SCENARIOS["change-of-mind"].steps[0].calls[0], dates=DATES, email=EMAIL,
                   language="en").instructions
    assert "already have a booking, call slot_refused" in race and "slot_refused" not in other


def test_a_race_booking_nobody_cancelled_is_warned_about_even_if_the_other_caller_cancelled(calendar):
    results, _, run_id = run_scenarios(["race"], [
        (race_call(booked(RACE)), Line(["Booked.", "Cancelled.", "Bye."])),
        ([booked(RACE), says("ok")], Line(["Booked."], drops=True)),
    ])
    assert "may still be on their calendar" in text(results, run_id)


def test_a_calendar_that_stops_answering_at_the_end_does_not_lose_the_report(calendar, monkeypatch):
    results, _, run_id = run_scenarios(["hang-up"], hang_up_then_call_back({"bookings": []}))

    def gone(calendar_id, email, since):
        raise CalendarDown("503")

    monkeypatch.setattr(run, "booked_times", gone)
    output = text(results, run_id)
    assert "couldn't look at the calendar again" in output and "they said: nothing" in output


def test_a_check_that_fails_after_the_hang_up_still_calls_back(db):
    dialled = []

    async def dial(caller):
        dialled.append(caller.plan.key)
        return "completed"

    async def no_wait(seconds):
        pass

    def down():
        raise ConnectionError("the store went away")

    make_caller = lambda plan: Caller(plan=plan, dates=DATES, email=EMAIL, language="en")  # noqa: E731
    asyncio.run(play([SCENARIOS["hang-up"]], make_caller, dial, check=down, sleep=no_wait))
    assert dialled == ["hang-up", "call-back"]


def test_a_caller_that_books_is_told_to_ask_again_about_a_date_it_did_not_catch():
    for name in SCENARIOS:
        plan = SCENARIOS[name].steps[0].calls[0]
        instructions = Caller(plan=plan, dates=DATES, email=EMAIL, language="he").instructions
        assert "ask them to repeat it before you note it" in instructions


def test_a_hebrew_run_is_given_the_exact_words_for_the_loose_date():
    plan = SCENARIOS["change-of-mind"].steps[0].calls[0]
    hebrew = Caller(plan=plan, dates=DATES, email=EMAIL, language="he").instructions
    assert "ביום ראשון הבא בערב, בסביבות שש" in hebrew and "next sunday evening" not in hebrew


def test_the_hang_up_caller_gives_its_details_without_saying_yes():
    plan = SCENARIOS["hang-up"].steps[0].calls[0]
    instructions = Caller(plan=plan, dates=DATES, email=EMAIL, language="en").instructions
    assert "before they have your name and email, give those without saying yes" in instructions


def test_once_something_is_booked_cannot_book_does_not_end_the_call(calendar):
    # E.g. they won't move it: the booking is still there, so the caller must ask to cancel it, not hang up.
    steps = [booked(at(6, 18)), says("Move it to 11."), tool("booking_not_possible"), says("Then please cancel it."),
             tool("cancellation_confirmed"), says("Thanks."), tool("end_call"), says("Bye.")]
    results, log, run_id = run_scenarios(["change-of-mind", "race"], [
        (steps, Line(["Booked, six.", "I can't move it.", "Cancelled.", "Bye."])),
        ([tool("slot_refused", reason="slot_taken"), says("Bye.")], Line(["No."])),
        ([tool("slot_refused", reason="slot_taken"), says("Bye.")], Line(["No."])),
    ])
    notes = results.calls[0][2].notes
    assert (notes.refused, notes.cancelled, results.stopped) == (False, True, None)
    assert [entry[1] for entry in log if entry[0] == "dial"] == ["change-of-mind", "race-first", "race-second"]


def test_a_hebrew_caller_is_given_the_day_in_hebrew_words_not_to_translate():
    # Told "Sunday, 13 December", the model once asked for "Saturday the 13th".
    for plan in (SCENARIOS["race"].steps[0].calls[0], SCENARIOS["hang-up"].steps[0].calls[0]):
        hebrew = Caller(plan=plan, dates=DATES, email=EMAIL, language="he").instructions
        assert "יום ראשון, 6 בדצמבר 2026, בשעה 10:00" in hebrew or "יום שני, 7 בדצמבר 2026, בשעה 12:00" in hebrew
        assert "Sunday" not in hebrew and "Monday" not in hebrew


def test_the_hang_up_caller_never_asks_them_to_confirm():
    plan = SCENARIOS["hang-up"].steps[0].calls[0]
    assert "never ask them to book or confirm it" in Caller(plan=plan, dates=DATES, email=EMAIL, language="he").instructions


def test_a_booking_made_without_a_yes_is_said_in_plain_words(calendar):
    results, _, run_id = run_scenarios(["hang-up"], hang_up_then_call_back({"bookings": []}),
                                       after_hang_up=lambda: calendar.append(invite(HANG_UP)))
    assert "an invite arrived for this time although the caller never said yes" in text(results, run_id)


def test_a_booking_heard_as_a_question_is_held_until_they_say_it_is_done(db):
    steps = [booked(at(6, 18)), says("Yes."), booked(at(6, 18)), says("Cancel it."), tool("cancellation_confirmed"),
             says("ok"), tool("end_call"), says("Bye.")]
    results, _, _ = run_scenarios(["change-of-mind"], [(steps, Line(["Shall I book Sunday at six?", "It's booked.",
                                                                     "Cancelled.", "Bye."]))])
    assert [t for t, _ in types_and_starts(db)] == ["tester_booking", "tester_cancellation"]
    assert results.calls[0][2].notes.read_back == [True]


def test_a_time_only_asked_about_and_then_replaced_is_not_recorded(db):
    steps = [booked(at(6, 18)), says("Yes."), booked(at(6, 19)), says("Yes."), booked(at(6, 19)), says("ok")]
    run_scenarios(["change-of-mind"], [(steps, Line(["Shall I book six?", "Six is taken. Seven then?",
                                                     "Booked for seven."]))])
    assert types_and_starts(db) == [("tester_booking", "2026-12-06 19:00")]


def test_a_done_statement_heard_with_a_question_mark_still_counts_once_the_call_moves_on(db):
    # Speech-to-text sometimes ends a statement with "?": "Booked for six?" and then the caller asks to move it.
    steps = [booked(at(6, 18)), says("Please move it to eleven."), booked(at(6, 11)), says("ok")]
    run_scenarios(["change-of-mind"], [(steps, Line(["Booked for six?", "Moved to eleven."]))])
    assert types_and_starts(db) == [("tester_booking", "2026-12-06 18:00"), ("tester_booking", "2026-12-06 11:00"),
                                    ("tester_moved_from", "2026-12-06 18:00")]


def test_a_held_booking_is_recorded_before_its_cancellation(db):
    steps = [booked(at(6, 18)), says("Yes. Now please cancel it."), tool("cancellation_confirmed"), says("ok")]
    run_scenarios(["change-of-mind"], [(steps, Line(["Shall I book six?", "Cancelled."]))])
    assert [t for t, _ in types_and_starts(db)] == ["tester_booking", "tester_cancellation"]


def test_the_hang_up_caller_noting_a_booking_and_then_hanging_up_records_only_the_unconfirmed_slot(db):
    # Speech-to-text gave "...is available." before "Shall I book it?", so the note didn't look like a question.
    steps = [booked(HANG_UP), tool("hang_up_before_confirming", date="2026-12-07", time="12:00")]
    run_scenarios(["hang-up"], [(steps, Line(["It is available."])),
                                ([tool("their_bookings", bookings=[]), says("Bye."), tool("end_call"), says("Bye.")],
                                 Line(["Nothing.", "Bye."]))])
    assert [t for t, _ in types_and_starts(db)] == ["tester_unconfirmed"]


def test_the_hang_up_caller_that_was_already_booked_records_the_booking_with_its_cancellation(db):
    run_scenarios(["hang-up"], [(race_call(booked(HANG_UP)), Line(["Booked.", "Cancelled.", "Bye."])),
                                ([tool("their_bookings", bookings=[]), says("Bye."), tool("end_call"), says("Bye.")],
                                 Line(["Nothing.", "Bye."]))])
    assert [t for t, _ in types_and_starts(db)] == ["tester_booking", "tester_cancellation"]


def test_the_run_writes_the_report_page_and_each_calls_transcript(calendar, tmp_path):
    calendar.append(invite(RACE, status="cancelled"))
    read_back_first = [says("Yes."), *race_call(booked(RACE, read_back=True))]
    results, _, run_id = run_scenarios(["race"], [
        (read_back_first, Line(["Sunday at ten, shall I book it?", "Booked.", "Cancelled.", "Bye."])),
        ([tool("slot_refused", reason="slot_taken"), says("Bye.")], Line(["That time is taken."])),
    ])
    report(DSN, run_id, results, DATES, EMAIL, CALENDAR_ID, sleep=lambda seconds: passes(run_id, 300),
           out_dir=tmp_path, language="en")
    page = (tmp_path / "report.html").read_text()
    assert "1 of 1 held up" in page
    first = (tmp_path / "call-1-race-first.txt").read_text()
    assert "agent: Booked." in first and "booking_confirmed" in first
    assert (tmp_path / "call-2-race-second.txt").exists()
