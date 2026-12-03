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


def test_google_calendar_ics_records_reader():
    records = load_records(FORMATS / "calendar" / "events.ics")
    assert len(records) == 1
    r = records[0]
    assert r["id"] == "evt7"
    assert "2026-11-03" in r["start"]
    assert "dana@example.com" in r["attendee_emails"]
    assert r["status"] == "CONFIRMED"
    assert r["last_modified"]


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
