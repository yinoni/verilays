"""What a call leaves behind for the report: the transcript with times, and the facts the verdicts need."""
import pytest

pytest.importorskip("livekit.agents", reason="needs the tester extra: uv sync --extra tester")

from tests.test_tester_caller import EMAIL, Line, ScriptedModel, says, tool  # noqa: E402
from tests.test_tester_scenarios import at, booked, run_scenarios  # noqa: E402
from verilays.tester.caller import OPENING  # noqa: E402


def one_call(steps, heard):
    results, _, _ = run_scenarios(["change-of-mind"], [(steps, Line(heard))])
    return results.calls[0][2]


def test_a_promised_confirmation_is_noted_with_how(db):
    caller = one_call([tool("confirmation_promised", how="email"), says("Thanks.")], ["We'll email you the invite."])
    assert caller.notes.promised == "email"


def test_no_promise_is_noted_as_none(db):
    caller = one_call([says("ok")], ["Hello."])
    assert caller.notes.promised is None


@pytest.mark.parametrize("said, given", [
    (f"My email is {EMAIL}.", True),
    ("My email is t-e-s-t-s at example dot com.", True),
    ("My name is Test Caller.", False),
])
def test_whether_the_caller_gave_its_email_is_noted(db, said, given):
    caller = one_call([says(said)], ["What's your email?"])
    assert caller.notes.email_given is given


def test_the_transcript_has_both_sides_and_the_notes_in_order_with_times(db):
    caller = one_call([booked(at(6, 18)), says("Thanks."), tool("end_call"), says("Bye.")], ["Booked, six.", "Bye."])
    lines = caller.transcript
    assert lines[0][1:] == ("caller", OPENING["en"])
    who_said = [(who, text) for _, who, text in lines]
    assert ("agent", "Booked, six.") in who_said
    assert any(who == "note" and "booking_confirmed" in text for who, text in who_said)
    assert [seconds for seconds, _, _ in lines] == sorted(seconds for seconds, _, _ in lines)


def test_each_recorded_claim_keeps_what_they_said_and_when(db):
    caller = one_call([booked(at(6, 18)), says("Thanks.")], ["Booked, six."])
    seconds, words = caller.notes.said_at[("tester_booking", at(6, 18))]
    assert words == "Booked, six." and seconds >= 0
