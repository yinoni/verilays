"""Each actions/records format produces the same Action/records table as the generic CSV planted cases."""
from pathlib import Path

import pytest
from click.testing import CliRunner

from verilays.cli import main
from verilays.lookback import load_actions, load_records, run_lookback, read_setup
from verilays.lookback.guess import draft_setup, summarize_tools

CASES = Path(__file__).parent / "cases"
FORMATS = Path(__file__).parent / "formats"


def test_retell_actions_pair_invocation_with_result_by_tool_call_id():
    actions = load_actions(FORMATS / "retell" / "mismatch_calls.json")
    assert len(actions) == 1
    a = actions[0]
    assert a.tool == "create_booking"
    assert a.call_id == "tc_1"
    assert a.agent == "agent_reception"
    assert a.arguments == {"start_time": "2026-11-03T10:00:00Z", "email": "dana@example.com"}
    assert a.result == {"booking_id": 7}


def test_vapi_actions_pair_tool_call_with_result_by_id():
    actions = load_actions(FORMATS / "vapi" / "mismatch_calls.json")
    assert len(actions) == 1
    a = actions[0]
    assert a.tool == "create_booking"
    assert a.call_id == "call_tool_1"
    assert a.agent == "asst_reception"
    assert a.arguments["email"] == "dana@example.com"
    assert a.result == {"booking_id": 7}


def test_langfuse_actions_map_observation_fields():
    actions = load_actions(FORMATS / "langfuse" / "mismatch_observations.json")
    assert len(actions) == 1
    a = actions[0]
    assert a.tool == "create_booking"
    assert a.call_id == "obs_1"
    assert a.arguments["start_time"] == "2026-11-03T10:00:00Z"
    assert a.result == {"booking_id": 7}


def _mismatch_verdict(actions_path, records_path=None):
    actions = load_actions(actions_path)
    records = load_records(records_path or CASES / "mismatch" / "records.csv")
    setups = read_setup((CASES / "mismatch" / "setup.yaml").read_text())
    [verdict] = run_lookback(actions, records, setups)
    assert verdict.status == "mismatch"
    assert verdict.diff[0].column == "start_time"
    return verdict


def test_retell_planted_mismatch_matches_generic_csv_verdict():
    _mismatch_verdict(FORMATS / "retell" / "mismatch_calls.json")


def test_vapi_planted_mismatch_matches_generic_csv_verdict():
    _mismatch_verdict(FORMATS / "vapi" / "mismatch_calls.json")


def test_langfuse_planted_mismatch_matches_generic_csv_verdict():
    _mismatch_verdict(FORMATS / "langfuse" / "mismatch_observations.json")


def test_excel_planted_mismatch_matches_generic_csv_verdict():
    pytest.importorskip("openpyxl")
    _mismatch_verdict(FORMATS / "excel" / "mismatch_actions.xlsx",
                      FORMATS / "excel" / "mismatch_records.xlsx")


def _backfill(actions, records, setup=None):
    args = ["backfill", "--actions", str(actions), "--records", str(records)]
    if setup is not None:
        args += ["--setup", str(setup)]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, result.output
    return result.output


CALENDAR = FORMATS / "calendar"


def test_a_google_calendar_event_id_is_the_uid_without_googles_suffix():
    records = load_records(CALENDAR / "clinic.ics")

    assert [r["id"] for r in records] == ["abc123", "def456"]
    assert records[0]["uid"] == "abc123@google.com"


def test_a_calendar_time_with_a_tzid_is_read_in_that_zone():
    [dana, _] = load_records(CALENDAR / "clinic.ics")

    # DTSTART;TZID=Asia/Jerusalem:20261202T100000 is 08:00 UTC.
    assert dana["start"] == "2026-12-02T10:00:00+02:00"


def test_every_guest_of_an_event_is_read_including_folded_lines():
    [dana, omer] = load_records(CALENDAR / "clinic.ics")

    assert dana["attendee_emails"] == ["clinic@sunrise.com", "dana@example.com"]
    assert omer["status"] == "CANCELLED"


def test_a_google_calendar_export_checks_end_to_end():
    report = _backfill(CALENDAR / "clinic_actions.csv", CALENDAR / "clinic.ics", CALENDAR / "clinic_setup.yaml")

    # c1: the agent's UTC time is the event's Jerusalem time, and the patient is one of two guests.
    assert "c1  id=abc123  start=2026-12-02T10:00:00+02:00  attendee_emails=clinic@sunrise.com, dana@example.com" in report
    assert "c2  cancelled later" in report
    assert "c3  missing  not found" in report
    assert "1 of 2 checked calls need attention (50%)." in report


def test_the_setup_guess_finds_google_event_ids():
    output = _backfill(CALENDAR / "clinic_actions.csv", CALENDAR / "clinic.ics")

    assert "couldn't find" not in output
    assert "id: event_id" in output
    assert "attendee_emails: email" in output
    assert "cancelled_value: CANCELLED" in output


def test_the_draft_setup_can_be_used_as_it_is():
    # A status column with no cancelled rows: the draft must not name it without its cancelled value.
    folder = CASES / "status_without_cancels"
    output = _backfill(folder / "actions.csv", folder / "records.csv")
    draft = output.split("Draft setup")[1].split("Pass --setup")[0]
    yaml_text = "\n".join(line for line in draft.splitlines() if not line.lstrip().startswith("#"))

    assert "create_booking" in read_setup(yaml_text)


def test_an_argument_named_like_a_reserved_column_stays_an_argument():
    folder = CASES / "argument_named_start_time"
    report = _backfill(folder / "actions.csv", folder / "records.csv", folder / "setup.yaml")

    # start_time is the booking's time and name the patient's, not the call's time and tool.
    assert "call-1  mismatch  start_time: expected 2026-11-03T10:00:00Z, got 2026-11-03T11:00:00Z" in report
    assert report.splitlines()[0].startswith("1 call from 2026-11-02T10:00:00Z")


def test_the_setup_can_name_the_actions_tables_own_columns():
    folder = CASES / "columns_override"
    report = _backfill(folder / "actions.csv", folder / "records.csv", folder / "setup.yaml")

    assert report.splitlines()[0] == "The checked call passed."
    assert "s-1  id=1" in report


def test_langfuse_calls_are_grouped_by_agent_not_by_trace():
    [action] = load_actions(FORMATS / "langfuse" / "mismatch_observations.json")

    assert action.agent == "langfuse"
    assert action.trace_id  # the trace is still kept, for linking back


def test_without_setup_prints_tools_and_draft_setup():
    result = CliRunner().invoke(main, [
        "backfill",
        "--actions", str(CASES / "mismatch" / "actions.csv"),
        "--records", str(CASES / "mismatch" / "records.csv"),
    ])
    assert result.exit_code == 0, result.output
    assert "create_booking" in result.output
    assert "1 call" in result.output
    assert "Draft setup" in result.output
    assert "lookup_field" in result.output
    assert "matched 1 of 1" in result.output
    assert "Pass --setup" in result.output
    assert "Needs attention" not in result.output


def test_guess_finds_lookup_and_compared_fields():
    # Use verified (fields match) — mismatch's start_time differs on purpose and wouldn't clear the bar.
    actions = load_actions(CASES / "verified" / "actions.csv")
    records = load_records(CASES / "verified" / "records.csv")
    draft = draft_setup(actions, records)
    assert "create_booking" in draft["tools"]
    tool = draft["tools"]["create_booking"]
    assert tool["lookup_field"] == {"id": "booking_id"}
    assert set(tool["fields_to_compare"]) >= {"start_time", "email"}
    assert draft["match_counts"]["create_booking"]["matched"] >= 1


def test_guess_says_plainly_when_ids_arent_in_the_records():
    actions = load_actions(CASES / "mismatch" / "actions.csv")
    records = [{"wrong_col": "x"}]
    draft = draft_setup(actions, records)
    assert draft["tools"] == {}
    assert "couldn't find" in draft["message"].lower()


def test_summarize_tools_lists_name_count_and_example_fields():
    actions = load_actions(CASES / "verified" / "actions.csv")
    summary = summarize_tools(actions)
    assert summary[0]["tool"] == "create_booking"
    assert summary[0]["count"] == 4
    assert "start_time" in summary[0]["example_fields"]


def test_a_retell_call_gives_its_end_so_the_agents_writes_during_it_arent_later_changes():
    from verilays.lookback.retell import read_retell_actions

    [action] = read_retell_actions([{
        "call_id": "call_1", "agent_id": "agent_reception",
        "start_timestamp": 1764759600000, "end_timestamp": 1764760140000,  # a 9-minute call
        "transcript_with_tool_calls": [
            {"role": "tool_call_invocation", "tool_call_id": "tc_1", "name": "create_booking", "arguments": "{}"},
            {"role": "tool_call_result", "tool_call_id": "tc_1", "content": "{\"event_id\": \"e1\"}"},
        ],
    }])

    assert action.time == "2025-12-03T11:00:00Z"
    assert action.ended_at == "2025-12-03T11:09:00Z"


def test_calendar_text_is_unescaped_and_a_guest_name_may_hold_a_colon(tmp_path):
    ics = tmp_path / "cal.ics"
    ics.write_text("\r\n".join([
        "BEGIN:VCALENDAR", "BEGIN:VEVENT", "UID:x1@google.com", "DTSTART:20261103T100000Z",
        "SUMMARY:Cut\\, wash\; blow-dry",
        'ATTENDEE;CN="Cohen: Dana";ROLE=REQ-PARTICIPANT:mailto:dana@example.com',
        "STATUS:CONFIRMED", "END:VEVENT", "END:VCALENDAR", ""]))

    [event] = load_records(ics)

    assert event["title"] == "Cut, wash; blow-dry"
    assert event["attendee_emails"] == ["dana@example.com"]
