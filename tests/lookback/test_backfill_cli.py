"""`verilays backfill` on planted file pairs: one folder per case under cases/, each with an actions CSV,
a records CSV and a setup YAML.

The actions CSV has call_id, time, agent, tool and result (the tool's answer as a JSON object); every
other column is one of the tool's arguments. The records CSV is the system's records, one per row.
"""
from pathlib import Path

from click.testing import CliRunner

from verilays.cli import main
from verilays.platforms import describe

CASES = Path(__file__).parent / "cases"


def backfill(case, setup="setup.yaml"):
    folder = CASES / case
    result = CliRunner().invoke(main, ["backfill", "--actions", str(folder / "actions.csv"),
                                       "--records", str(folder / "records.csv"),
                                       "--setup", str(folder / setup)])
    assert result.exit_code == 0, result.output
    return result.output


def counts(report, agent):
    """The agent's row of the results table: verified, mismatch, missing, ambiguous, unchecked."""
    [line] = [line for line in report.splitlines() if line.split()[:1] == [agent]]
    return [int(n) for n in line.split()[1:]]


def test_verified_counts_per_agent_and_shows_verified_examples():
    report = backfill("verified")

    assert counts(report, "receptionist") == [3, 0, 0, 0, 0]
    assert counts(report, "sales") == [1, 0, 0, 0, 0]
    verified_block = report.split("Verified examples")[-1].split("Couldn't check")[0]
    example_lines = [line for line in verified_block.splitlines() if line.startswith("call-")]
    assert 2 <= len(example_lines) <= 3
    assert "call-1  id=1  start_time=2026-11-03T10:00:00Z  email=dana@example.com" in report


def test_when_everything_passed_the_report_says_so_first():
    report = backfill("verified")
    lines = report.splitlines()

    assert lines[0] == "All 4 checked calls passed."
    # The calls are out of order in the file; the window is the first and the last.
    assert lines[1].startswith("4 calls from 2026-11-02T09:00:00Z to 2026-11-02T12:00:00Z, checked at ")
    assert "No misses in 4 calls: fewer than about 1 in 2 fail." in report
    assert "Verilays only read these files. It never called the agent's tools." in report
    assert "call-4  id=4" not in report  # 2-3 verified examples, not all of them


def test_a_report_with_misses_doesnt_say_all_passed():
    report = backfill("mismatch")

    assert "passed" not in report.splitlines()[0]
    assert report.splitlines()[0].startswith("1 call from 2026-11-02T10:00:00Z to 2026-11-02T10:00:00Z")
    assert "1 of 1 checked calls need attention (100%)." in report
    assert "Verilays only read these files. It never called the agent's tools." in report


def test_missing_may_have_been_deleted_when_the_records_cant_show_deletions():
    report = backfill("missing_maybe_deleted")

    assert "call-1  missing  not found now: may have been deleted since" in report
    assert counts(report, "receptionist") == [0, 0, 1, 0, 0]


def test_missing_is_not_found_when_the_records_have_a_status_column():
    report = backfill("missing_with_status_column")

    assert "call-1  missing  not found\n" in report


def test_changed_after_the_call_is_ambiguous_and_not_counted_against_the_agent():
    report = backfill("changed_later")

    # call-1's record changed after the call; call-2's changed before it, so the agent wrote it wrong.
    assert ("call-1  changed later  start_time: expected 2026-11-03T10:00:00Z, got 2026-11-03T11:00:00Z"
            "  (last changed 2026-11-05T08:00:00Z)") in report
    assert "call-2  mismatch  start_time: expected 2026-11-03T12:00:00Z, got 2026-11-03T13:00:00Z" in report
    assert counts(report, "receptionist") == [0, 2, 0, 1, 0]
    assert "2 of 2 checked calls need attention (100%)" in report


def test_the_agents_own_write_just_after_the_call_is_not_a_later_change():
    report = backfill("changed_later")

    # call-3's record was last changed 4 seconds after the call: that's the agent writing it, wrong.
    assert "call-3  mismatch  start_time: expected 2026-11-03T14:00:00Z, got 2026-11-03T15:00:00Z" in report


def test_a_change_counts_as_later_only_after_the_call_ended():
    report = backfill("changed_after_a_long_call")

    # Both calls ran 10:00-10:09. call-1's record changed during the call (the agent's write): mismatch.
    # call-2's changed at 10:30, after the call: someone else.
    assert "call-1  mismatch  start_time" in report
    assert "call-2  changed later" in report
    # ended_at is the call's end, not one of the tool's arguments.
    assert "ended_at" not in report


def test_cancelled_after_the_call_is_ambiguous_and_not_counted_against_the_agent():
    report = backfill("cancelled_later")

    assert "call-1  cancelled later  (last changed 2026-11-04T08:00:00Z)" in report
    # call-2 was cancelled before the call, so the agent wrote a cancelled booking.
    assert "call-2  mismatch  status: expected confirmed, got cancelled" in report
    assert counts(report, "receptionist") == [0, 1, 0, 2, 0]


def test_a_cancel_we_cant_date_is_not_blamed_on_the_agent():
    report = backfill("cancelled_later")

    # call-3's record is cancelled with no last-changed time: it may have been cancelled after the call.
    assert "call-3  cancelled (we can't tell when)" in report
    assert "call-3  mismatch" not in report
    assert "1 of 1 checked calls need attention (100%)." in report


def test_no_id_in_the_answer_is_unchecked_not_verified():
    report = backfill("unchecked_no_id")

    assert "Couldn't check\ncall-1  no id in the answer (booking_id)" in report
    assert counts(report, "receptionist") == [0, 0, 0, 0, 1]
    assert "No call could be checked." in report


def test_an_unreadable_result_is_unchecked():
    report = backfill("unchecked_unreadable_result")

    assert "call-1  the result wasn't readable" in report
    assert counts(report, "receptionist") == [0, 0, 0, 0, 1]


def test_more_than_one_record_for_an_id_is_unchecked():
    report = backfill("unchecked_two_records_for_an_id")

    assert "call-1  more than one record matched id=7" in report
    assert counts(report, "receptionist") == [0, 0, 0, 0, 1]


def test_two_calls_that_resolve_to_the_same_record_are_a_duplicate():
    report = backfill("duplicate")

    assert "call-2  duplicate  same record as call-1 (id=7)" in report
    # An update of the booking a create made is the normal flow, not a duplicate.
    assert "call-3  duplicate" not in report
    assert "1 of 3 checked calls need attention (33%)" in report


def test_updates_and_cancels_of_one_booking_are_not_duplicates():
    report = backfill("reschedule_same_record")

    # call-2 and call-3 reschedule booking 7 (its id is their argument); call-4 cancels it.
    for call in ("call-2", "call-3", "call-4"):
        assert f"{call}  duplicate" not in report
    # call-5 creates a booking the answer says is 7 again: a second create of one record, "7" and 7 alike.
    assert "call-5  duplicate  same record as call-1 (id=7)" in report


def test_the_setup_can_say_a_tool_makes_one_record_per_call():
    report = backfill("reschedule_same_record", setup="setup_forced.yaml")

    assert "call-3  duplicate  same record as call-2 (id=7)" in report
    # Still never across tools: a reschedule isn't a duplicate of the create.
    assert "call-2  duplicate" not in report


def test_a_duplicate_counts_toward_the_rate_whatever_its_status():
    report = backfill("duplicate_changed_later")

    # Both calls' record changed after them (ambiguous); call-2 is still a second create of it.
    assert "call-2  duplicate  same record as call-1 (id=7)" in report
    assert "1 of 1 checked calls need attention (100%)." in report


def test_tools_without_a_check_are_listed_once_and_left_out_of_the_counts():
    report = backfill("read_only_tools")

    assert "Not checked (no setup for these tools): check_availability \u00d73, get_slots \u00d71" in report
    assert "Couldn't check" not in report
    assert counts(report, "receptionist") == [1, 0, 0, 0, 0]
    assert report.splitlines()[0] == "The checked call passed."
    assert "No misses in 1 calls" in report


def test_printed_values_are_trimmed():
    report = backfill("read_only_tools")

    # The record's email is "Dana@Example.com " with a trailing space.
    assert "call-4  id=1  start_time=2026-11-03T10:00:00Z  email=Dana@Example.com\n" in report


def test_without_an_id_the_record_is_found_by_the_compared_fields_together():
    report = backfill("found_by_fields")

    assert "call-1  found by start_time, email  start_time=2026-11-03T10:00:00Z  email=dana@example.com" in report
    # call-2 has no answer at all, and no record has its start_time and email together.
    assert "call-2  missing  not found now: may have been deleted since" in report


def test_more_than_one_record_for_the_compared_fields_is_a_possible_double_booking():
    report = backfill("double_booking")

    assert ("call-1  possible double booking  2 records match start_time=2026-11-03T10:00:00Z, email=dana@example.com"
            in report)
    assert counts(report, "receptionist") == [0, 1, 0, 0, 0]


def test_values_are_compared_after_light_normalisation():
    report = backfill("normalisation")

    # call-1: padded text, an email in another case, 4 and 4.0, the same instant in two timezones, 10:00
    # and 10:00:00. call-2: a time without a timezone is compared as wall clock time, and the report says so.
    # call-3: the same wall clock time in two timezones is two different instants.
    assert counts(report, "receptionist") == [2, 1, 0, 0, 0]
    assert ("call-2  id=2  start_time=2026-11-03 10:00:00+00:00  email=omer@example.com  name=Omer  party_size=2"
            "  arrival=09:30:00  start_time compared as wall clock time: one side has no timezone") in report


def test_the_ambiguous_sentence_covers_any_change_after_the_agents_write():
    assert describe("ambiguous", {}) == "Ambiguous: the record changed after the agent's write (someone else changed it, or it changed after it was verified)"


def test_mismatch_shows_the_column_the_expected_and_the_observed_value():
    report = backfill("mismatch")

    assert "call-1  mismatch  start_time: expected 2026-11-03T10:00:00Z, got 2026-11-03T11:00:00Z" in report


def test_a_time_that_differs_is_shown_in_the_expected_values_timezone():
    report = backfill("normalisation")

    # call-3: the agent sent 12:00+02:00 and the record has 12:00Z, i.e. 14:00+02:00.
    assert "call-3  mismatch  start_time: expected 2026-11-03T12:00:00+02:00, got 2026-11-03T14:00:00+02:00" in report


def test_a_cancel_tool_that_cancelled_is_verified():
    report = backfill("cancel_tool")

    # The calendar writes CANCELLED and the setup says cancelled: one status, and it's what the call asked for.
    assert report.splitlines()[0] == "The checked call passed."


def test_two_calls_for_one_time_written_in_two_timezones_are_a_duplicate():
    report = backfill("duplicate_two_timezones")

    assert "call-2  duplicate  same record as call-1" in report
