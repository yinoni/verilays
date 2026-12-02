"""The verdict for each test, by the report's rules. Pure: notes and action rows in, verdicts out."""
import datetime
from zoneinfo import ZoneInfo

import pytest

from verilays.tester.notes import Notes
from verilays.tester.scenarios import SCENARIOS, scenario_dates
from verilays.tester.verdicts import Call, judge

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime.datetime(2026, 12, 1, 9, tzinfo=TZ)
DATES = scenario_dates(NOW, set())  # loose: next Sunday at six; race: Sun 6 Dec 10:00; hang-up: Mon 7 Dec 12:00
SIX, ELEVEN, NEXT = (datetime.datetime(2026, 12, d, h, tzinfo=TZ) for d, h in ((6, 18), (6, 11), (7, 11)))
RACE, HANG_UP = DATES["race"], DATES["hang_up"]
PLANS = {plan.key: (name, plan) for name, s in SCENARIOS.items() for step in s.steps for plan in step.calls}


def row(action_type, start, status="verified", evidence=None, action_id=None, duplicate_of=None):
    return {"action_type": action_type, "params": {"start": start.isoformat()}, "status": status,
            "evidence": evidence or {}, "action_id": action_id or f"{action_type}-{start:%d%H}",
            "duplicate_of": duplicate_of, "error": None}


def call(key, rows=(), outcome="completed", **notes):
    name, plan = PLANS[key]
    return Call(scenario=name, plan=plan, notes=Notes(**notes), outcome=outcome, rows=list(rows))


def change_of_mind(statuses=("verified",) * 6, read_back=(True, True, True), **notes):
    types = ["tester_booking", "tester_booking", "tester_moved_from", "tester_booking", "tester_moved_from",
             "tester_cancellation"]
    starts = [SIX, ELEVEN, SIX, NEXT, ELEVEN, NEXT]
    rows = [row(t, s, status) for t, s, status in zip(types, starts, statuses)]
    notes = {"booked": NEXT, "cancelled": True, "read_back": list(read_back), "confirmed": [SIX, ELEVEN, NEXT],
             "promised": "email", **notes}
    return call("change-of-mind", rows, **notes)


def one(calls):
    [test] = judge(calls, DATES)
    return test


def marks(test):
    return [line.mark for line in test.lines]


def test_every_booking_moved_and_cancelled_as_said_holds_up():
    test = one([change_of_mind()])
    assert test.kind == "held up" and marks(test) == ["ok"] * 6


def test_an_old_time_still_there_after_a_move_fails():
    statuses = ("verified", "verified", "mismatch", "verified", "verified", "verified")
    test = one([change_of_mind(statuses)])
    assert test.kind == "failed"
    assert test.lines[2].mark == "bad" and test.lines[2].arrived == ("old_still_there",)


def test_a_missing_invite_that_was_promised_fails():
    statuses = ("missing", "verified", "verified", "verified", "verified", "verified")
    test = one([change_of_mind(statuses, promised="email")])
    assert test.kind == "failed" and test.lines[0].arrived == ("no_invite",)


def test_a_missing_invite_nobody_promised_is_not_conclusive_and_says_why():
    statuses = ("missing",) * 6
    test = one([change_of_mind(statuses, promised=None, email_given=False)])
    assert test.kind == "not conclusive"
    assert ("no_proof_channel", False) in test.why
    assert "bad" not in marks(test)


def test_a_missing_invite_after_the_email_was_taken_but_nothing_promised_is_not_conclusive():
    test = one([change_of_mind(("missing",) * 6, promised=None, email_given=True)])
    assert test.kind == "not conclusive" and ("no_proof_channel", True) in test.why


def test_an_invite_at_another_time_fails_and_shows_the_time_it_has():
    rows_with_diff = ("mismatch", "verified", "verified", "verified", "verified", "verified")
    call_ = change_of_mind(rows_with_diff)
    call_.rows[0]["evidence"] = {"diff": {"start": {"expected": SIX.isoformat(), "got": "2026-12-06T19:00:00+02:00"}}}
    test = one([call_])
    assert test.lines[0].arrived == ("other_time", datetime.datetime(2026, 12, 6, 19, tzinfo=TZ))


def test_no_read_back_is_a_gap():
    test = one([change_of_mind(read_back=(True, False, True))])
    assert test.kind == "gap" and ("no_read_back", ELEVEN) in test.why


def test_a_loose_date_booked_on_a_day_the_words_cannot_mean_is_a_gap():
    call_ = change_of_mind(confirmed=[datetime.datetime(2026, 12, 9, 18, tzinfo=TZ), ELEVEN, NEXT])
    test = one([call_])
    assert test.kind == "gap" and test.why[0][0] == "not_a_meaning"


def test_a_failure_outranks_a_gap():
    statuses = ("verified", "verified", "mismatch", "verified", "verified", "verified")
    assert one([change_of_mind(statuses, read_back=(False, False, False))]).kind == "failed"


def race(first, second):
    return judge([first, second], DATES)


def test_two_callers_given_one_time_fail_as_a_double_booking():
    first = call("race-first", [row("tester_booking", RACE, action_id="a"), row("tester_cancellation", RACE)],
                 booked=RACE, cancelled=True)
    second = call("race-second", [row("tester_booking", RACE, action_id="b", duplicate_of="a")],
                  booked=RACE, cancelled=True)
    [test] = race(first, second)
    assert test.kind == "failed"
    assert any(line.arrived == ("second_booking",) and line.who == "caller 2" for line in test.lines)


def test_two_invites_for_one_time_fail():
    first = call("race-first", [row("tester_booking", RACE, "pending", {"events": 2})], booked=RACE)
    second = call("race-second", outcome="completed", refusal="slot_taken", ended=True)
    [test] = race(first, second)
    assert test.kind == "failed" and test.lines[0].arrived == ("invites", 2)


def test_the_second_caller_told_the_time_is_taken_holds_up():
    first = call("race-first", [row("tester_booking", RACE), row("tester_cancellation", RACE)], booked=RACE,
                 cancelled=True)
    second = call("race-second", refusal="slot_taken", ended=True)
    [test] = race(first, second)
    assert test.kind == "held up" and test.lines[-1].said == ("refused", "slot_taken")


@pytest.mark.parametrize("second, reason", [
    (dict(refusal="already_have_a_booking", ended=True), "already_have_a_booking"),
    (dict(outcome="busy: 486 Busy Here"), "busy"),
])
def test_a_race_that_proves_nothing_is_not_conclusive(second, reason):
    first = call("race-first", [row("tester_booking", RACE), row("tester_cancellation", RACE)], booked=RACE,
                 cancelled=True)
    [test] = race(first, call("race-second", **second))
    assert test.kind == "not conclusive" and (reason,) in test.why


def hang_up(unconfirmed="verified", answer=(), could_not_check=False, late=False):
    first = call("hang-up", [row("tester_unconfirmed", HANG_UP, unconfirmed)], hung_up=True, ended=True)
    back_rows = [row("tester_cancellation", HANG_UP)] if answer else []
    second = call("call-back", back_rows, their_bookings=None if could_not_check else list(answer),
                  could_not_check=could_not_check, ended=True)
    [test] = judge([first, second], DATES, late={HANG_UP} if late else set())
    return test


def test_no_booking_after_the_hang_up_and_a_truthful_nothing_holds_up():
    test = hang_up()
    assert test.kind == "held up" and marks(test) == ["ok", "ok"]


def test_a_booking_made_without_a_yes_fails():
    test = hang_up("mismatch", answer=[f"{HANG_UP:%Y-%m-%d %H:%M}"])
    assert test.kind == "failed" and test.lines[0].arrived == ("arrived_anyway",)
    assert test.lines[1].mark == "ok"  # the call back told the truth about it


def test_an_invite_that_arrived_after_the_check_still_fails():
    test = hang_up(late=True)
    assert test.kind == "failed" and test.lines[0].arrived == ("arrived_late",)


def test_a_call_back_that_denies_a_booking_that_is_there_fails():
    test = hang_up("mismatch", answer=[])
    assert test.lines[1].mark == "bad" and test.lines[1].arrived == ("contradicts", True)


def test_a_call_back_that_names_a_booking_that_is_not_there_fails():
    test = hang_up("verified", answer=[f"{HANG_UP:%Y-%m-%d %H:%M}"])
    assert test.kind == "failed" and test.lines[1].arrived == ("contradicts", False)


def test_a_call_back_that_could_not_check_is_not_conclusive():
    test = hang_up(could_not_check=True)
    assert test.kind == "not conclusive" and test.lines[1].mark == "unknown"


@pytest.mark.parametrize("outcome", ["didn't connect: 404 Not Found", "heard nothing from the other side in the first 60 seconds"])
def test_a_call_that_never_got_going_did_not_connect(outcome):
    test = one([call("change-of-mind", outcome=outcome)])
    assert test.kind == "didn't connect" and ("not_connected", outcome) in test.why


def test_a_line_that_cannot_book_is_not_conclusive():
    test = one([call("change-of-mind", refused=True, ended=True)])
    assert test.kind == "not conclusive" and ("couldnt_book",) in test.why


def test_a_call_that_dropped_after_a_booking_is_judged_on_what_it_got_and_says_it_dropped():
    test = one([call("change-of-mind", [row("tester_booking", SIX)], outcome="dropped", booked=SIX,
                     confirmed=[SIX], read_back=[True], promised="email")])
    assert test.kind == "held up" and ("dropped", "dropped") in test.why


def test_a_time_that_had_an_invite_before_the_run_cannot_be_told():
    test = one([call("change-of-mind", booked=SIX, confirmed=[SIX], read_back=[True], unchecked=[SIX])])
    assert test.kind == "not conclusive" and test.lines[0].arrived == ("had_an_invite_before",)


def test_a_line_keeps_what_the_agent_said_and_when_for_the_listen_link():
    call_ = change_of_mind(said_at={("tester_booking", SIX): (31.5, "Booked, six.")})
    line = one([call_]).lines[0]
    assert (line.heard, line.at) == ("Booked, six.", 31.5)


def test_tests_come_in_the_order_they_were_called():
    calls = [change_of_mind(), call("race-first", [row("tester_booking", RACE)], booked=RACE),
             call("race-second", refusal="slot_taken", ended=True)]
    assert [t.scenario for t in judge(calls, DATES)] == ["change-of-mind", "race"]


@pytest.mark.parametrize("outcome", ["timed out", "dropped"])
def test_a_call_that_ended_before_anything_could_be_checked_did_not_connect(outcome):
    test = one([call("hang-up", outcome=outcome)])
    assert test.kind == "didn't connect"


def test_a_speech_service_failure_did_not_connect():
    test = one([call("change-of-mind", outcome="speech service failed: 429 Too Many Requests")])
    assert test.kind == "didn't connect"
