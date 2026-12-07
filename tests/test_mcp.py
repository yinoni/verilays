import asyncio
import dataclasses
import json
import sys
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from click.testing import CliRunner
from mcp import Client
from psycopg.conninfo import make_conninfo

import verilays
from tests.conftest import DSN
from tests.test_report import report, seed
from tests.test_trust import HOUR, history
from verilays import store
from verilays import trust as trust_records
from verilays.cli import main
from verilays.mcp import build_server, connect_read_only, list_actions, summary

PAST_DEADLINE = 180  # seed's deadline is a minute after the action; its late window ends a minute after that


def statuses(result):
    return sorted(action["status"] for action in result["actions"])


def test_default_returns_final_failures_and_verified_duplicates_but_not_plain_verified(db):
    seed(db, "create_booking", "verified", params={"room": 1}, seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "missing", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "failed", error="RuntimeError('api down')")
    seed(db, "create_booking", "expired", error="ConnectionError('crm is down')")
    seed(db, "create_booking", "ambiguous", evidence={"changed_after_verify": True})
    seed(db, "create_booking", "mismatch", seconds_ago=PAST_DEADLINE,
         evidence={"diff": {"room": {"expected": 4, "got": 5}}})
    first = seed(db, "create_booking", "verified", params={"room": 9}, seconds_ago=PAST_DEADLINE + 15)
    second = seed(db, "create_booking", "verified", params={"room": 9}, duplicate_of=first,
                  seconds_ago=PAST_DEADLINE)

    result = list_actions(DSN)

    assert statuses(result) == ["ambiguous", "expired", "failed", "mismatch", "missing", "verified"]
    duplicate = next(a for a in result["actions"] if a["status"] == "verified")
    assert duplicate["action_id"] == str(second)
    assert duplicate["duplicate_of"] == str(first)
    assert all(action["final"] for action in result["actions"])
    assert result["truncated"] is False


def test_verdicts_that_can_still_change_are_left_out(db):
    seed(db, "create_booking", "mismatch", evidence={"diff": {}})  # before its deadline
    seed(db, "create_booking", "pending")
    seed(db, "create_booking", "check_error", error="VERILAYS_POSTGRES_BOOKINGS is not set")
    first = seed(db, "create_booking", "verified", params={"room": 9}, seconds_ago=15)
    seed(db, "create_booking", "verified", params={"room": 9}, duplicate_of=first)  # before its deadline

    assert list_actions(DSN)["actions"] == []


def test_an_action_has_the_reason_from_the_report_and_no_internal_columns(db, monkeypatch):
    seed(db, "create_booking", "mismatch", seconds_ago=PAST_DEADLINE,
         evidence={"diff": {"start_time": {"expected": "10:00", "got": "11:00:00"}}})

    [action] = list_actions(DSN)["actions"]

    report_line = report(monkeypatch).split("Needs attention\n")[1].splitlines()[0]
    assert action["reason"] == report_line
    assert action["diff"] == {"start_time": {"expected": "10:00", "got": "11:00:00"}}
    assert action["params"] == {"room": 4, "start_time": "10:00"}
    assert set(action) == {"action_id", "tool", "status", "final", "reason", "diff", "params", "run_id",
                           "span_id", "duplicate_of", "created_at", "checker_version"}
    assert action["checker_version"] is None  # seeded by hand, no worker verdict behind it


def test_newest_first_capped_at_50_with_truncated_set(db):
    for room in range(51):
        seed(db, "create_booking", "missing", params={"room": room}, seconds_ago=PAST_DEADLINE)

    result = list_actions(DSN)

    rooms = [action["params"]["room"] for action in result["actions"]]
    assert rooms == list(range(50, 0, -1))
    assert result["truncated"] is True


def test_status_replaces_the_needs_attention_default(db):
    seed(db, "create_booking", "verified", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "missing")

    assert statuses(list_actions(DSN, status=["verified"])) == ["verified"]


def test_tool_keeps_only_that_tools_actions(db):
    seed(db, "create_booking", "missing", seconds_ago=PAST_DEADLINE)
    seed(db, "cancel_booking", "missing", seconds_ago=PAST_DEADLINE)

    [action] = list_actions(DSN, tool="cancel_booking")["actions"]

    assert action["tool"] == "cancel_booking"


def test_run_id_returns_the_whole_run_verified_included(db):
    seed(db, "create_booking", "verified", run_id="trace-1", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "missing", run_id="trace-1", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "missing", run_id="trace-2", seconds_ago=PAST_DEADLINE)

    result = list_actions(DSN, run_id="trace-1")

    assert statuses(result) == ["missing", "verified"]
    assert {action["run_id"] for action in result["actions"]} == {"trace-1"}


def test_status_narrows_a_run(db):
    seed(db, "create_booking", "verified", run_id="trace-1", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "missing", run_id="trace-1", seconds_ago=PAST_DEADLINE)

    assert statuses(list_actions(DSN, run_id="trace-1", status=["missing"])) == ["missing"]


@pytest.mark.parametrize("since", ["1h", (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()])
def test_since_takes_a_duration_or_an_iso_timestamp(db, since):
    seed(db, "create_booking", "missing", params={"room": 1}, seconds_ago=2 * 3600)
    seed(db, "create_booking", "missing", params={"room": 2}, seconds_ago=PAST_DEADLINE)

    [action] = list_actions(DSN, since=since)["actions"]

    assert action["params"] == {"room": 2}


def test_since_that_is_neither_format_is_refused(db):
    with pytest.raises(ValueError):
        list_actions(DSN, since="yesterday")


def test_include_pending_returns_a_mismatch_before_its_deadline_as_not_final(db):
    seed(db, "create_booking", "mismatch", evidence={"diff": {}})  # before its deadline

    [action] = list_actions(DSN, include_pending=True)["actions"]

    assert action["status"] == "mismatch"
    assert action["final"] is False


@pytest.mark.parametrize("rows, truncated", [(3, False), (4, True)])
def test_truncated_only_when_more_rows_matched_than_limit(db, rows, truncated):
    for room in range(rows):
        seed(db, "create_booking", "missing", params={"room": room}, seconds_ago=PAST_DEADLINE)

    result = list_actions(DSN, limit=3)

    assert len(result["actions"]) == 3
    assert result["truncated"] is truncated


@pytest.mark.parametrize("limit", [0, -1])
def test_limit_below_one_is_refused(db, limit):
    with pytest.raises(ValueError):
        list_actions(DSN, limit=limit)


def test_summary_puts_each_action_in_one_place(db):
    seed(db, "create_booking", "verified", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "verified", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "mismatch", seconds_ago=PAST_DEADLINE, evidence={"diff": {}})
    seed(db, "create_booking", "mismatch", evidence={"diff": {}})  # before its deadline
    seed(db, "create_booking", "pending")
    seed(db, "send_email", "missing", seconds_ago=PAST_DEADLINE)

    tools = summary(DSN)["tools"]

    assert tools["create_booking"]["verified"] == 2
    assert tools["create_booking"]["verified_late"] == 0
    assert tools["create_booking"]["needs_attention"]["mismatch"]["count"] == 1
    assert tools["create_booking"]["still_checking"] == {"mismatch": 1, "pending": 1}
    assert tools["send_email"]["needs_attention"]["missing"]["count"] == 1
    assert tools["send_email"]["verified"] == 0
    assert tools["send_email"]["still_checking"] == {}


def test_summary_needs_attention_counts_equal_what_list_actions_returns(db):
    seed(db, "create_booking", "mismatch", seconds_ago=PAST_DEADLINE, evidence={"diff": {}})
    seed(db, "create_booking", "mismatch", evidence={"diff": {}})  # before its deadline
    seed(db, "create_booking", "missing", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "failed", error="RuntimeError('api down')")
    seed(db, "send_email", "expired", error="ConnectionError('smtp is down')")

    for tool, counts in summary(DSN)["tools"].items():
        for status, group in counts["needs_attention"].items():
            assert group["count"] == len(list_actions(DSN, status=[status], tool=tool)["actions"])


def test_summary_of_only_pending_actions_is_not_empty(db):
    seed(db, "create_booking", "pending")
    seed(db, "create_booking", "verified")  # before its deadline

    tool = summary(DSN)["tools"]["create_booking"]

    del tool["trust"]
    assert tool == {"recorded": 2, "needs_attention": {}, "verified": 0, "verified_late": 0, "duplicates": 0,
                    "still_checking": {"pending": 1, "verified": 1}, "systems": ["postgres"]}


def test_summary_counts_the_duplicates_that_trust_counts_as_failures(db):
    first = seed(db, "create_booking", "verified", seconds_ago=PAST_DEADLINE + 15)
    seed(db, "create_booking", "verified", duplicate_of=first, seconds_ago=PAST_DEADLINE)  # otherwise looks fine
    seed(db, "create_booking", "missing", duplicate_of=first, seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "verified", duplicate_of=first, seconds_ago=2 * 3600)
    seed(db, "create_booking", "verified", duplicate_of=first)  # before its deadline: not counted yet

    tool = summary(DSN)["tools"]["create_booking"]

    assert (tool["duplicates"], tool["trust"]["failures"]) == (3, 3)
    # verified is what a person would call clean: the repeats are not in it. recorded is every action.
    assert (tool["verified"], tool["recorded"], tool["still_checking"]) == (1, 5, {"verified": 1})
    assert summary(DSN, since="1h")["tools"]["create_booking"]["duplicates"] == 2


def test_summary_since_leaves_an_older_action_out(db):
    seed(db, "create_booking", "missing", seconds_ago=2 * 3600)
    seed(db, "create_booking", "missing", seconds_ago=PAST_DEADLINE)

    assert summary(DSN, since="1h")["tools"]["create_booking"]["needs_attention"]["missing"]["count"] == 1


def test_summary_says_how_long_ago_each_status_began(db):
    seed(db, "create_booking", "missing", seconds_ago=2 * 86400 + 7 * 3600 + 30)
    seed(db, "create_booking", "missing")
    seed(db, "create_booking", "mismatch", seconds_ago=5 * 3600 + 40 * 60 + 10, evidence={"diff": {}})

    needs_attention = summary(DSN)["tools"]["create_booking"]["needs_attention"]

    assert needs_attention["missing"]["oldest"] == "2d 7h ago"
    assert needs_attention["mismatch"]["oldest"] == "5h 40m ago"


def test_summary_groups_a_status_by_the_fields_that_differed(db):
    room = {"room": {"expected": 101, "got": 102}}
    date = {"date": {"expected": "2026-12-01", "got": "2026-12-02"}}
    for _ in range(3):
        seed(db, "create_booking", "mismatch", seconds_ago=PAST_DEADLINE + 10, evidence={"diff": room})
    newest = seed(db, "create_booking", "mismatch", seconds_ago=PAST_DEADLINE,
                  evidence={"diff": {**room, **date}})
    seed(db, "create_booking", "mismatch", seconds_ago=PAST_DEADLINE, evidence={"diff": "not an object"})
    seed(db, "create_booking", "mismatch", evidence={"diff": room})  # before its deadline: not counted
    seed(db, "create_booking", "missing", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "verified", seconds_ago=PAST_DEADLINE, evidence={"diff": room})

    needs_attention = summary(DSN)["tools"]["create_booking"]["needs_attention"]

    assert needs_attention["mismatch"]["count"] == 5
    by_field = needs_attention["mismatch"]["by_field"]
    assert {field: (entry["count"], entry["example_action_id"]) for field, entry in by_field.items()} == {
        "room": (4, str(newest)),
        "date": (1, str(newest)),
    }
    assert "by_field" not in needs_attention["missing"]


BOOKING_CHECK = {"table": "bookings", "fields_to_compare": {"room": "room", "start_time": "start_time"},
                 "expected": None}
DAY = 86400


def checked(db, tool, status, seconds_ago, diff=None):
    """An action from action.postgres comparing room and start_time, final, with that diff."""
    evidence = {"diff": diff} if diff else None
    action_id = seed(db, tool, status, evidence=evidence, seconds_ago=seconds_ago)
    db.execute("UPDATE verilays_actions SET \"check\" = %s WHERE action_id = %s",
               (psycopg.types.json.Jsonb(BOOKING_CHECK), action_id))
    return action_id


def failing_since_at(db, action_id):
    return db.execute("SELECT created_at FROM verilays_actions WHERE action_id = %s",
                      (action_id,)).fetchone()["created_at"].isoformat()


def by_field(since=None):
    return summary(DSN, since=since)["tools"]["create_booking"]["needs_attention"]["mismatch"]["by_field"]


ROOM = {"room": {"expected": 4, "got": 5}}
START = {"start_time": {"expected": "10:00", "got": "11:00:00"}}


def test_failing_since_restarts_after_the_field_matched_again(db):
    checked(db, "create_booking", "mismatch", 7 * DAY, ROOM)
    checked(db, "create_booking", "verified", DAY)
    today = checked(db, "create_booking", "mismatch", 3600, ROOM)
    checked(db, "create_booking", "mismatch", PAST_DEADLINE, ROOM)

    assert by_field()["room"]["failing_since_at"] == failing_since_at(db, today)
    assert by_field()["room"]["failing_since"] == "1h ago"


def test_failing_since_is_per_field_while_another_field_keeps_failing(db):
    week = checked(db, "create_booking", "mismatch", 7 * DAY, START)
    checked(db, "create_booking", "mismatch", 2 * DAY, {**START, **ROOM})
    checked(db, "create_booking", "mismatch", DAY, START)  # room matched here
    room_broke = checked(db, "create_booking", "mismatch", 3600, {**START, **ROOM})

    fields = by_field()

    assert fields["start_time"]["failing_since_at"] == failing_since_at(db, week)
    assert fields["room"]["failing_since_at"] == failing_since_at(db, room_broke)


def test_failing_since_of_a_field_that_never_matched_is_its_first_failure(db):
    checked(db, "create_booking", "missing", 3 * DAY)  # compared nothing: not a match
    first = checked(db, "create_booking", "mismatch", 2 * DAY, ROOM)
    checked(db, "create_booking", "mismatch", DAY, ROOM)

    assert by_field()["room"]["failing_since_at"] == failing_since_at(db, first)


def test_failing_since_looks_back_beyond_since(db):
    first = checked(db, "create_booking", "mismatch", 7 * DAY, ROOM)
    checked(db, "create_booking", "mismatch", 1800, ROOM)

    assert by_field(since="1h")["room"]["failing_since_at"] == failing_since_at(db, first)


def test_failing_since_is_none_once_the_field_matched_after_its_last_failure(db):
    checked(db, "create_booking", "mismatch", 2 * DAY, ROOM)
    checked(db, "create_booking", "verified", DAY)

    assert by_field()["room"]["failing_since"] is None


def test_summary_says_which_systems_checked_each_tool(db):
    seed(db, "create_booking", "missing")
    moved = seed(db, "create_booking", "verified", seconds_ago=PAST_DEADLINE)
    db.execute("UPDATE verilays_actions SET system = 'custom' WHERE action_id = %s", (moved,))
    seed(db, "send_email", "missing")

    tools = summary(DSN)["tools"]

    assert tools["create_booking"]["systems"] == ["custom", "postgres"]
    assert tools["send_email"]["systems"] == ["postgres"]


def test_summary_since_compares_with_the_window_before(db):
    seed(db, "create_booking", "mismatch", seconds_ago=30 * 60, evidence={"diff": {}})  # this hour
    seed(db, "create_booking", "mismatch", seconds_ago=90 * 60, evidence={"diff": {}})  # the hour before
    seed(db, "create_booking", "missing", seconds_ago=90 * 60)
    seed(db, "create_booking", "verified", seconds_ago=90 * 60)
    seed(db, "create_booking", "missing", seconds_ago=3 * 3600)  # older than both: left out
    seed(db, "send_email", "missing", seconds_ago=90 * 60)  # recovered: nothing this hour

    tools = summary(DSN, since="1h")["tools"]

    assert list(tools["create_booking"])[:3] == ["trust", "needs_attention", "previous_window"]
    assert tools["create_booking"]["needs_attention"]["mismatch"]["count"] == 1
    assert "missing" not in tools["create_booking"]["needs_attention"]
    assert tools["create_booking"]["verified"] == 0
    assert tools["create_booking"]["previous_window"] == {"mismatch": 1, "missing": 1}
    assert tools["send_email"]["needs_attention"] == {}
    assert tools["send_email"]["previous_window"] == {"missing": 1}


def test_summary_without_since_has_no_previous_window(db):
    seed(db, "create_booking", "missing")

    assert "previous_window" not in summary(DSN)["tools"]["create_booking"]


def test_summary_of_an_empty_store_says_so(db):
    assert summary(DSN) == {"agent": "no actions recorded", "tools": {}}


def a_mixed_agent(db):
    """One tool of each state, with an unknown on the trusted one."""
    history(db, "book", ["verified"] * 49 + ["verified_late"], start=2 * HOUR)
    history(db, "book", ["ambiguous"])
    history(db, "refund", ["verified", "mismatch"])
    history(db, "cancel", ["verified"])


def test_each_tool_carries_the_same_trust_that_trusted_returns(db):
    a_mixed_agent(db)

    tools = summary(DSN)["tools"]

    assert {name: tool["trust"] for name, tool in tools.items()} == {
        name: dataclasses.asdict(verilays.trusted(name)) for name in ("book", "refund", "cancel")}
    assert [tools[name]["trust"]["state"] for name in ("book", "refund", "cancel")] == [
        "trusted", "not_trusted", "new"]
    assert json.loads(json.dumps(tools)) == tools  # it goes over MCP as JSON


def test_the_whole_agent_line_is_the_reports(db, monkeypatch):
    a_mixed_agent(db)

    assert summary(DSN)["agent"] == report(monkeypatch).splitlines()[0]


def test_since_changes_the_counts_but_not_the_trust(db):
    history(db, "refund", ["mismatch"], start=3 * DAY)  # nothing newer: outside any recent window
    seed(db, "book", "missing", seconds_ago=PAST_DEADLINE)

    everything, recent = summary(DSN), summary(DSN, since="1h")

    assert recent["agent"] == everything["agent"]
    assert recent["tools"]["refund"]["trust"] == everything["tools"]["refund"]["trust"]
    assert recent["tools"]["refund"] | {"trust": None} == {
        "trust": None, "recorded": 0, "needs_attention": {}, "previous_window": {}, "verified": 0, "verified_late": 0,
        "duplicates": 0, "still_checking": {}, "systems": []}


def test_summary_judges_a_tool_by_its_saved_rule(db):
    history(db, "book", ["verified", "verified"])
    db.execute("""UPDATE verilays_actions SET trust = '{"needs": 2}'""")

    trust = summary(DSN)["tools"]["book"]["trust"]

    assert (trust["state"], trust["needs"]) == ("trusted", 2)


def test_summary_reads_a_store_from_before_the_trust_column(db):
    history(db, "book", ["verified"])
    db.execute("ALTER TABLE verilays_actions DROP COLUMN trust")

    assert summary(DSN)["tools"]["book"]["trust"]["needs"] == 50


def test_an_action_recorded_while_the_summary_is_read_does_not_break_it(db, monkeypatch):
    history(db, "book", ["verified"])
    read_all = trust_records.read_all

    def read_all_then_record(conn):
        records = read_all(conn)
        seed(db, "new_tool", "missing", seconds_ago=PAST_DEADLINE,
             evidence={"diff": {"room": {"expected": 1, "got": 2}}})
        return records

    monkeypatch.setattr(trust_records, "read_all", read_all_then_record)

    assert list(summary(DSN)["tools"]) == ["book"]  # the whole answer is from one moment


def test_the_store_connection_keeps_the_dsns_own_options(db):
    db.execute("CREATE SCHEMA mcp_app")
    try:
        dsn = make_conninfo(DSN, options="-c search_path=mcp_app")
        store.create_table(dsn)
        store.insert_action(dsn, "in_the_schema", "postgres", {"room": 1}, None)

        assert list(summary(dsn)["tools"]) == ["in_the_schema"]
        assert [a["tool"] for a in list_actions(dsn, include_pending=True, status=["pending"])["actions"]] == [
            "in_the_schema"]
        with connect_read_only(dsn) as conn, pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("DELETE FROM verilays_actions")
    finally:
        db.execute("DROP SCHEMA mcp_app CASCADE")


def said_over_mcp(tool, arguments, dsn=DSN):
    return over_mcp(tool, arguments, dsn).content[0].text


def test_a_dsn_that_makes_no_sense_tells_the_agent_so():
    assert "couldn't read the action store" in said_over_mcp("summary", {}, dsn="not-a-connection-string")


def test_a_since_too_large_to_count_is_refused_like_any_bad_one(db):
    assert "since must be" in said_over_mcp("summary", {"since": "99999999999h"})


def test_a_user_who_may_not_read_the_table_is_told_to_grant_it(db):
    db.execute("DROP ROLE IF EXISTS mcp_no_grant")
    db.execute("CREATE ROLE mcp_no_grant LOGIN PASSWORD 'x'")
    try:
        text = said_over_mcp("summary", {}, dsn=make_conninfo(DSN, user="mcp_no_grant", password="x"))
    finally:
        db.execute("DROP ROLE mcp_no_grant")

    assert "grant it SELECT" in text


def test_a_query_the_store_cancels_is_not_called_unreachable(db):
    with psycopg.connect(DSN) as holder:
        holder.execute("LOCK TABLE verilays_actions IN ACCESS EXCLUSIVE MODE")
        text = said_over_mcp("summary", {}, dsn=make_conninfo(DSN, options="-c statement_timeout=300ms"))

    assert "took too long" in text


def test_the_store_connection_refuses_writes(db):
    with connect_read_only(DSN) as conn:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("DELETE FROM verilays_actions")


def test_mcp_without_a_dsn_fails_with_a_clear_message(monkeypatch):
    monkeypatch.delenv("VERILAYS_DSN", raising=False)

    result = CliRunner().invoke(main, ["mcp"])

    assert result.exit_code != 0
    assert "set VERILAYS_DSN" in result.output


def test_mcp_without_the_extra_says_to_install_it(monkeypatch):
    monkeypatch.setenv("VERILAYS_DSN", DSN)
    monkeypatch.setitem(sys.modules, "mcp", None)  # as if `mcp` isn't installed

    result = CliRunner().invoke(main, ["mcp"])

    assert result.exit_code != 0
    assert "verilays[mcp]" in result.output


def over_mcp(tool, arguments, dsn=DSN):
    """Call a tool through the server, as an agent's client does."""
    async def call():
        async with Client(build_server(dsn)) as client:
            return await client.call_tool(tool, arguments)

    return asyncio.run(call())


@pytest.mark.parametrize("tool,arguments,reason", [
    ("summary", {"since": "yesterday"}, "since must be a duration like '1h' or an ISO timestamp, got 'yesterday'"),
    ("list_actions", {"limit": 0}, "limit must be a whole number of at least 1, got 0"),
])
def test_a_bad_argument_tells_the_agent_what_was_wrong(db, tool, arguments, reason):
    result = over_mcp(tool, arguments)

    assert result.is_error
    assert reason in result.content[0].text


def test_the_server_returns_the_summary_with_the_trust(db):
    history(db, "book", ["mismatch"])

    answer = json.loads(over_mcp("summary", {}).content[0].text)

    assert answer["tools"]["book"]["trust"]["state"] == "not_trusted"


@pytest.mark.parametrize("dsn,reason", [
    ("postgresql://x:y@127.0.0.1:1/z", "couldn't reach the action store"),
    (make_conninfo(DSN, options="-c search_path=nowhere"), "no Verilays actions table"),
])
def test_a_store_that_cannot_be_read_tells_the_agent_so(db, dsn, reason):
    for tool in ("summary", "list_actions"):
        result = over_mcp(tool, {}, dsn)

        assert result.is_error
        assert reason in result.content[0].text
        assert "127.0.0.1" not in result.content[0].text  # the address stays with the server
