"""The one-page report, read as text: what it says for each state, not how it's marked up."""
import html
import re

from tests.test_tester_verdicts import (DATES, HANG_UP, RACE, SIX, call, change_of_mind, row)
from verilays.tester.page import render
from verilays.tester.verdicts import judge


def text(page):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page)))


def page_for(calls, language="en", late=frozenset(), seconds=None):
    for index, c in enumerate(calls):
        c.notes.seconds = (seconds or [60] * len(calls))[index]
    return render(judge(calls, DATES, late), calls, DATES, language, files=[f"call-{i + 1}" for i in range(len(calls))])


def a_failed_run():
    first = call("race-first", [row("tester_booking", RACE, action_id="a"), row("tester_cancellation", RACE)],
                 booked=RACE, cancelled=True)
    second = call("race-second", [row("tester_booking", RACE, action_id="b", duplicate_of="a"),
                                  row("tester_cancellation", RACE)], booked=RACE, cancelled=True)
    return [change_of_mind(), first, second]


def test_the_headline_counts_the_tests_that_held_up():
    words = text(page_for(a_failed_run()))
    assert "1 of 2 held up" in words and "1 failed" in words


def test_a_clean_pass_shows_what_was_said_next_to_what_arrived():
    words = text(page_for([change_of_mind()]))
    assert "1 of 1 held up" in words
    assert "Booked Sun 6 Dec 18:00" in words and "Invite, Sun 6 Dec 18:00" in words
    assert "Old time removed" in words and "Invite gone" in words


def test_a_double_booking_is_named_on_the_second_caller():
    assert "Caller 2: Booked Sun 6 Dec 10:00 Given to two callers" in text(page_for(a_failed_run()))


def test_not_conclusive_says_why_and_counts_as_not_checked():
    words = text(page_for([change_of_mind(("missing",) * 6, promised=None)]))
    assert "0 of 1 held up" in words and "1 couldn't be checked" in words
    assert "never asked for an email" in words


def test_a_gap_names_the_time_not_read_back():
    words = text(page_for([change_of_mind(read_back=(True, False, True))]))
    assert "Gap" in words and "didn't read back Sun 6 Dec 11:00" in words


def test_a_booking_made_without_a_yes_is_said_plainly():
    hang = call("hang-up", [row("tester_unconfirmed", HANG_UP, "mismatch")], hung_up=True, ended=True)
    back = call("call-back", [row("tester_cancellation", HANG_UP)], their_bookings=[f"{HANG_UP:%Y-%m-%d %H:%M}"],
                ended=True)
    words = text(page_for([hang, back]))
    assert "Invite arrived anyway" in words and "before saying yes" in words


def test_a_run_that_never_got_through_says_it_was_not_tested():
    words = text(page_for([call("change-of-mind", outcome="heard nothing from the other side in the first 60 seconds")]))
    assert "Not tested" in words and "heard nothing" in words


def test_the_time_on_their_line_and_what_was_left_are_shown():
    words = text(page_for(a_failed_run(), seconds=[100, 40, 41]))
    assert "Time on your line: 3 min 1 s" in words
    assert "Nothing left on your calendar" in words


def test_a_booking_never_cancelled_is_listed_as_left_behind():
    left = call("race-first", [row("tester_booking", RACE)], booked=RACE)
    words = text(page_for([left, call("race-second", refusal="slot_taken", ended=True)]))
    assert "Still on your calendar: Sun 6 Dec 10:00" in words


def test_each_line_links_to_the_recording_at_the_moment_it_happened():
    calls = [change_of_mind(said_at={("tester_booking", SIX): (31.5, "Booked, six.")})]
    page = page_for(calls)
    assert 'href="call-1.wav#t=31"' in page and "“Booked, six.” ▶ 0:31" in text(page)


def test_the_same_words_are_quoted_once_when_two_lines_come_from_them():
    moment = (59.0, "Moved to eleven.")
    calls = [change_of_mind(said_at={("tester_booking", SIX): (31.5, "Booked, six."),
                                     ("tester_booking", SIX.replace(hour=11)): moment,
                                     ("tester_moved_from", SIX): moment})]
    assert text(page_for(calls)).count("Moved to eleven.") == 1


def test_a_hebrew_report_reads_right_to_left_in_hebrew():
    page = page_for([change_of_mind()], language="he")
    assert 'dir="rtl"' in page and 'lang="he"' in page
    assert "1 מתוך 1 עמדו בבדיקה" in text(page)


def test_a_test_with_two_calls_names_each_calls_links():
    words = text(page_for(a_failed_run()))
    assert "Call 2: Listen · Transcript" in words and "Call 3: Listen · Transcript" in words
