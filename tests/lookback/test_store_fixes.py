"""Look-back with the store and live systems: reruns, alerts, and lookups against a real Postgres."""
import os

import psycopg
import pytest
from click.testing import CliRunner

from tests.lookback.test_store_and_live import CASES
from tests.test_webhook import webhook  # noqa: F401 (fixture)
from tests.conftest import bookings  # noqa: F401 (fixture)
from tests.test_worker import platform  # noqa: F401 (fixture)
from verilays.cli import main
from verilays.lookback import live
from verilays.lookback.live import PostgresConnections, RateLimiter, check_live
from verilays.lookback.types import Action, ToolSetup
from verilays.mcp import list_actions
from verilays.worker import run_once

DSN = os.environ.get("VERILAYS_TEST_DSN", "postgresql://verilays:verilays@localhost:55432/verilays")


def backfill(*args):
    result = CliRunner().invoke(main, ["backfill", *map(str, args)])
    assert result.exit_code == 0, result.output
    return result.output


def case(name, *extra):
    folder = CASES / name
    return backfill("--actions", folder / "actions.csv", "--records", folder / "records.csv",
                    "--setup", folder / "setup.yaml", *extra)


@pytest.fixture
def store(db, monkeypatch):
    monkeypatch.setenv("VERILAYS_DSN", DSN)
    return db


@pytest.fixture
def clinic(db, monkeypatch):
    """The clinic's own bookings table, read through VERILAYS_POSTGRES_CLINIC (the setup's db: clinic)."""
    db.execute("DROP TABLE IF EXISTS clinic_bookings")
    db.execute("CREATE TABLE clinic_bookings (id int PRIMARY KEY, start_time timestamptz, email text)")
    db.execute("INSERT INTO clinic_bookings VALUES"
               " (1, '2026-11-03T10:00:00Z', 'dana@example.com'),"
               " (2, '2026-11-03T11:00:00Z', 'omer@example.com'),"
               " (3, '2026-11-03T12:00:00Z', 'lior@example.com')")
    monkeypatch.delenv("VERILAYS_POSTGRES", raising=False)
    monkeypatch.setenv("VERILAYS_POSTGRES_CLINIC", DSN)
    yield db
    db.execute("DROP TABLE clinic_bookings")


def write_live_case(tmp_path):
    (tmp_path / "actions.csv").write_text(
        "call_id,time,agent,tool,result,start_time,email\n"
        'c1,2026-11-02T10:00:00Z,receptionist,create_booking,"{""booking_id"": 1}",2026-11-03T10:00:00Z,dana@example.com\n'
        'c2,2026-11-02T10:05:00Z,receptionist,create_booking,"{""booking_id"": 2}",2026-11-03T11:00:00Z,omer@example.com\n'
        'c3,2026-11-02T10:10:00Z,receptionist,create_booking,"{""booking_id"": 3}",2026-11-03T12:00:00Z,lior@example.com\n')
    (tmp_path / "setup.yaml").write_text(
        "tools:\n  create_booking:\n    system: postgres\n    db: clinic\n    table: clinic_bookings\n"
        "    lookup_field: {id: booking_id}\n    fields_to_compare: [start_time, email]\n")
    return tmp_path / "actions.csv", tmp_path / "setup.yaml"


def test_live_checks_of_different_bookings_are_not_duplicates(clinic, tmp_path):
    actions, setup = write_live_case(tmp_path)

    report = backfill("--actions", actions, "--setup", setup)

    assert report.splitlines()[0] == "All 3 checked calls passed."
    assert "duplicate" not in report


def test_a_live_run_opens_one_read_only_connection_with_the_workers_timeout(clinic, tmp_path, monkeypatch):
    actions, setup = write_live_case(tmp_path)
    opened = []
    real_connect = psycopg.connect

    def counting_connect(*args, **kwargs):
        opened.append(kwargs)
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(live.psycopg, "connect", counting_connect)
    backfill("--actions", actions, "--setup", setup)

    [settings] = opened
    assert settings["connect_timeout"] == 5
    assert "statement_timeout=5s" in settings["options"]
    assert "default_transaction_read_only=on" in settings["options"]


def test_the_live_connection_refuses_writes(clinic):
    connections = PostgresConnections()
    try:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            connections.get("clinic").execute("DELETE FROM clinic_bookings")
    finally:
        connections.close()
    assert clinic.execute("SELECT count(*) AS n FROM clinic_bookings").fetchone()["n"] == 3


def test_a_second_teams_file_with_the_same_call_ids_is_checked_not_skipped(store, tmp_path):
    records = tmp_path / "records.csv"
    records.write_text("id,start_time,email\n1,2026-11-03T10:00:00Z,dana@example.com\n")
    setup = CASES / "mismatch" / "setup.yaml"
    header = "call_id,time,agent,tool,result,start_time,email\n"
    team_a = tmp_path / "team_a.csv"
    team_a.write_text(header + 'call-1,2026-11-02T10:00:00Z,a,create_booking,"{""booking_id"": 1}",'
                               "2026-11-03T10:00:00Z,dana@example.com\n")
    team_b = tmp_path / "team_b.csv"
    team_b.write_text(header + 'call-1,2026-11-02T10:00:00Z,b,create_booking,"{""booking_id"": 1}",'
                               "2026-11-03T12:00:00Z,dana@example.com\n")

    first = backfill("--actions", team_a, "--records", records, "--setup", setup)
    second = backfill("--actions", team_b, "--records", records, "--setup", setup)

    assert "The checked call passed." in first
    assert "call-1  mismatch  start_time: expected 2026-11-03T12:00:00Z" in second
    assert 'Stored under source "file-' in second


def test_a_platform_export_is_stored_under_the_platforms_name(store):
    formats = CASES.parent / "formats"
    report = backfill("--actions", formats / "retell" / "mismatch_calls.json",
                      "--records", CASES / "mismatch" / "records.csv", "--setup", CASES / "mismatch" / "setup.yaml")

    assert 'Stored under source "retell"' in report


def test_lookback_failures_never_reach_the_webhook(store, webhook, tmp_path):  # noqa: F811
    # Look-back is report-only: checking past weeks mustn't send one alert per old failure.
    case("mismatch")
    case("missing_maybe_deleted")
    case("changed_later")

    run_once()

    assert webhook.received == []


def test_the_webhook_still_sends_the_workers_own_failures_next_to_lookback_rows(store, webhook, bookings):  # noqa: F811
    from tests.test_worker import book_tool, late_deadline, only_row

    book_tool(writes=False)(room=4, start_time="10:00")  # the decorator's call: says booked, wrote nothing
    late = late_deadline(only_row(bookings))
    case("mismatch")

    run_once(now=late)
    run_once(now=late)

    assert webhook.statuses() == ["missing"]


def test_a_recheck_keeps_the_stored_verdict_current(store, tmp_path):
    folder = CASES / "mismatch"
    args = ["--actions", folder / "actions.csv", "--setup", folder / "setup.yaml", "--source", "team"]
    backfill(*args, "--records", folder / "records.csv")
    empty = tmp_path / "records.csv"
    empty.write_text("id,start_time,email\n")

    backfill(*args, "--records", empty, "--recheck")  # the booking is gone now

    [row] = store.execute("SELECT status, attempts FROM verilays_actions WHERE source = 'team'").fetchall()
    assert (row["status"], row["attempts"]) == ("missing", 2)


def test_lookback_verdicts_are_never_sent_to_langfuse_as_scores(store, platform):  # noqa: F811
    case("unchecked_no_id")
    case("mismatch")

    run_once()

    assert all(not p.sent for p in platform)


def test_an_unchecked_lookback_call_is_not_final(store):
    case("unchecked_no_id")

    assert list_actions(DSN)["actions"] == []
    [action] = list_actions(DSN, include_pending=True)["actions"]
    assert action["status"] == "unchecked"
    assert action["final"] is False


def test_a_tool_without_a_check_is_not_stored(store):
    case("unchecked_no_id")  # call-2 is send_sms, which the setup doesn't check

    spans = [r["span_id"] for r in store.execute("SELECT span_id FROM verilays_actions").fetchall()]
    assert spans == ["call-1"]


def test_a_second_create_of_a_stored_booking_is_still_a_duplicate(store, tmp_path):
    header = "call_id,time,agent,tool,result,start_time,email\n"
    row = '{call},{time},a,create_booking,"{{""booking_id"": 7}}",2026-11-03T11:00:00Z,dana@example.com\n'
    actions = tmp_path / "actions.csv"
    actions.write_text(header + row.format(call="call-1", time="2026-11-02T10:00:00Z"))
    args = ["--records", CASES / "mismatch" / "records.csv", "--setup", CASES / "mismatch" / "setup.yaml",
            "--source", "team", "--actions", actions]
    backfill(*args)

    # The next export has the same call again plus a retry that made the booking a second time.
    actions.write_text(header + row.format(call="call-1", time="2026-11-02T10:00:00Z")
                       + row.format(call="call-2", time="2026-11-02T10:05:00Z"))
    report = backfill(*args)

    assert "call-2  duplicate  same record as call-1 (id=7)" in report


def test_a_live_google_event_matches_a_guest_among_several():
    action = Action(call_id="tc1", time="2026-12-01T09:00:00Z", agent="a", tool="book",
                    arguments={"start": "2026-12-02T08:00:00Z", "email": "dana@example.com"},
                    result={"event_id": "abc123"})
    setup = ToolSetup(lookup_field={"id": "event_id"},
                      fields_to_compare={"start": "start", "attendee_email": "email"}, system="google_calendar")
    event = {"id": "abc123", "status": "confirmed", "updated": "2026-12-01T09:00:01Z",
             "start": {"dateTime": "2026-12-02T10:00:00+02:00"}, "end": {"dateTime": "2026-12-02T10:30:00+02:00"},
             "attendees": [{"email": "clinic@sunrise.com"}, {"email": "dana@example.com"}]}

    verdict = check_live(action, setup, RateLimiter(0), google_events=[event])

    assert verdict.status == "verified"


def test_the_store_report_words_lookback_rows_in_lookbacks_terms(store):
    from verilays.report import report

    case("changed_later")
    case("missing_with_status_column")
    text = report(DSN)

    assert "changed later: start_time: expected 2026-11-03T10:00:00Z, got 2026-11-03T11:00:00Z" in text
    assert "changed after verified" not in text
    [missing] = [line for line in text.splitlines()[1:] if line.split()[1:2] == ["missing"]]
    assert "  not found; checked by verilays" in missing
    assert "not found after" not in text


def test_a_lookback_duplicate_is_a_duplicate_in_the_store_report_and_the_mcp_server(store):
    from verilays.report import report

    case("duplicate")
    first = store.execute("SELECT action_id FROM verilays_actions WHERE span_id = 'call-1'").fetchone()["action_id"]

    assert f"duplicate of {str(first)[:8]}" in report(DSN)
    [action] = list_actions(DSN)["actions"]
    assert action["duplicate_of"] == str(first)


def test_live_postgres_reads_the_columns_the_setup_expects(clinic, tmp_path):
    clinic.execute("ALTER TABLE clinic_bookings ADD COLUMN channel text DEFAULT 'agent'")
    actions, setup = write_live_case(tmp_path)
    setup.write_text(setup.read_text() + "    expected: {channel: agent}\n")

    report = backfill("--actions", actions, "--setup", setup)

    assert report.splitlines()[0] == "All 3 checked calls passed."


def test_a_live_postgres_uuid_id_is_found(db, monkeypatch, tmp_path):
    db.execute("DROP TABLE IF EXISTS uuid_bookings")
    db.execute("CREATE TABLE uuid_bookings (id uuid PRIMARY KEY, day date)")
    db.execute("INSERT INTO uuid_bookings VALUES ('3f2b6a1e-2c4d-4e5f-8a9b-0c1d2e3f4a5b', '2026-11-03')")
    monkeypatch.setenv("VERILAYS_POSTGRES", DSN)
    (tmp_path / "a.csv").write_text(
        "call_id,time,agent,tool,result,day\n"
        'c1,2026-11-02T10:00:00Z,a,book,"{""id"": ""3f2b6a1e-2c4d-4e5f-8a9b-0c1d2e3f4a5b""}",2026-11-03\n')
    (tmp_path / "s.yaml").write_text(
        "tools:\n  book:\n    system: postgres\n    table: uuid_bookings\n    lookup_field: id\n"
        "    fields_to_compare: [day]\n")
    try:
        report = backfill("--actions", tmp_path / "a.csv", "--setup", tmp_path / "s.yaml")
    finally:
        db.execute("DROP TABLE uuid_bookings")

    assert report.splitlines()[0] == "The checked call passed."


def test_a_live_calendar_lookup_without_what_it_needs_is_unchecked_not_missing(monkeypatch):
    monkeypatch.setenv("VERILAYS_GOOGLE_CALENDAR", "clinic@group.calendar.google.com")
    action = Action(call_id="tc1", time="2026-12-01T09:00:00Z", agent="a", tool="book",
                    arguments={"start": "2026-12-02T08:00:00Z"}, result={})
    setup = ToolSetup(lookup_field=None, fields_to_compare={"start": "start", "attendee_emails": "email"},
                      system="google_calendar")

    verdict = check_live(action, setup, RateLimiter(0), google_service=object())

    assert verdict.status == "unchecked"
    assert "start and attendee email" in verdict.reason
