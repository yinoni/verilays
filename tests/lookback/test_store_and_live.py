"""#118: look-back results in the action store, worker ignores them, live checks."""
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

import verilays
from verilays.cli import main
from verilays.lookback.live import RateLimiter, check_live, event_as_record
from verilays.lookback.persist import persist_verdicts, should_check
from verilays.lookback.setup_yaml import read_setup
from verilays.lookback.types import Action, ToolSetup, Verdict
from verilays.store import find_lookback_action

CASES = Path(__file__).parent / "cases"


@pytest.fixture
def dsn(db):
    return os.environ.get("VERILAYS_TEST_DSN", "postgresql://verilays:verilays@localhost:55432/verilays")


def test_source_column_exists_after_init(db):
    row = db.execute(
        "SELECT 1 FROM information_schema.columns"
        " WHERE table_name = 'verilays_actions' AND column_name = 'source'"
    ).fetchone()
    assert row is not None


def test_backfill_writes_lookback_row_to_the_store(db, dsn, monkeypatch):
    monkeypatch.setenv("VERILAYS_DSN", dsn)
    folder = CASES / "mismatch"
    result = CliRunner().invoke(main, [
        "backfill",
        "--actions", str(folder / "actions.csv"),
        "--records", str(folder / "records.csv"),
        "--setup", str(folder / "setup.yaml"),
        "--source", "files",
    ])
    assert result.exit_code == 0, result.output
    row = db.execute("SELECT * FROM verilays_actions WHERE source = 'files'").fetchone()
    assert row is not None
    assert row["status"] == "mismatch"
    assert row["span_id"] == "call-1"
    assert row["params"]  # only checked fields
    assert "start_time" in row["params"]
    assert row["evidence"]["diff"]["start_time"]["expected"]
    assert row["source"] == "files"


def test_second_run_skips_final_and_retries_unchecked(db, dsn, monkeypatch):
    monkeypatch.setenv("VERILAYS_DSN", dsn)
    folder = CASES / "mismatch"
    args = ["backfill", "--actions", str(folder / "actions.csv"),
            "--records", str(folder / "records.csv"), "--setup", str(folder / "setup.yaml"),
            "--source", "files"]
    assert CliRunner().invoke(main, args).exit_code == 0
    second = CliRunner().invoke(main, args)
    assert second.exit_code == 0, second.output
    assert "skipped 1" in second.output or "skipped 1" in (second.stderr or "")
    # recheck forces a rewrite
    third = CliRunner().invoke(main, [*args, "--recheck"])
    assert third.exit_code == 0, third.output
    assert "wrote 1" in third.output or "wrote 1" in (third.stderr or "")
    row = db.execute("SELECT attempts FROM verilays_actions WHERE source = 'files'").fetchone()
    assert row["attempts"] >= 2


def test_worker_ignores_lookback_rows(db, dsn, monkeypatch):
    monkeypatch.setenv("VERILAYS_DSN", dsn)
    folder = CASES / "mismatch"
    CliRunner().invoke(main, [
        "backfill", "--actions", str(folder / "actions.csv"),
        "--records", str(folder / "records.csv"), "--setup", str(folder / "setup.yaml"),
        "--source", "files",
    ])
    before = db.execute("SELECT status, updated_at FROM verilays_actions WHERE source = 'files'").fetchone()
    verilays.init(dsn)
    from verilays.worker import run_once
    run_once()
    after = db.execute("SELECT status, updated_at FROM verilays_actions WHERE source = 'files'").fetchone()
    assert after["status"] == before["status"]
    assert after["updated_at"] == before["updated_at"]


def test_report_shows_unchecked(db, dsn, monkeypatch):
    monkeypatch.setenv("VERILAYS_DSN", dsn)
    folder = CASES / "unchecked_no_id"
    CliRunner().invoke(main, [
        "backfill", "--actions", str(folder / "actions.csv"),
        "--records", str(folder / "records.csv"), "--setup", str(folder / "setup.yaml"),
        "--source", "files",
    ])
    from verilays.report import report
    text = report(dsn)
    assert "unchecked" in text


def test_should_check_skips_final_unless_recheck():
    assert should_check(None, False) is True
    assert should_check({"status": "verified"}, False) is False
    assert should_check({"status": "unchecked"}, False) is True
    assert should_check({"status": "verified"}, True) is True


def test_live_google_calendar_cancelled_later():
    action = Action(
        call_id="tc1", time="2026-11-02T10:00:00Z", agent="a", tool="book",
        arguments={"start": "2026-11-03T10:00:00Z", "attendee_email": "dana@example.com"},
        result={"event_id": "evt1"},
    )
    setup = ToolSetup(
        lookup_field={"id": "event_id"},
        fields_to_compare={"start": "start", "attendee_email": "attendee_email"},
        system="google_calendar",
    )
    records = [{
        "id": "evt1", "event_id": "evt1",
        "start": "2026-11-03T10:00:00Z",
        "attendee_email": "dana@example.com",
        "attendee_emails": "dana@example.com",
        "last_modified": "2026-11-04T08:00:00Z",
        "status": "cancelled",
    }]
    verdict = check_live(action, setup, RateLimiter(0), google_events=records)
    assert verdict.status == "ambiguous"
    assert verdict.reason == "cancelled later"


def test_live_postgres_uses_injected_records():
    action = Action(
        call_id="tc1", time="2026-11-02T10:00:00Z", agent="a", tool="create_booking",
        arguments={"start_time": "2026-11-03T10:00:00Z", "email": "dana@example.com"},
        result={"booking_id": 7},
    )
    setup = ToolSetup(
        lookup_field={"id": "booking_id"},
        fields_to_compare={"start_time": "start_time", "email": "email"},
        system="postgres",
        table="bookings",
    )
    verdict = check_live(
        action, setup, RateLimiter(0),
        postgres_records=[{"id": 7, "start_time": "2026-11-03T11:00:00Z", "email": "dana@example.com"}],
    )
    assert verdict.status == "mismatch"
