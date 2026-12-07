import time

import psycopg
import pytest

import verilays
from tests.conftest import DSN
from tests.test_report import report, seed

HOUR = 3600  # older than seed()'s one minute deadline, so every verdict is final


def history(db, tool, statuses, start=HOUR):
    """One action per status, oldest first; returns their ids."""
    return [seed(db, tool, status, seconds_ago=start + len(statuses) - i) for i, status in enumerate(statuses)]


def test_fifty_clean_actions_are_trusted_verified_late_included(db):
    history(db, "book", ["verified"] * 49 + ["verified_late"])

    record = verilays.trusted("book")

    assert record
    assert (record.state, record.clean, record.failures) == ("trusted", 50, 0)
    assert record.reason == "50 of the last 50 clean"


def test_a_tool_under_fifty_is_new_and_not_trusted(db):
    history(db, "book", ["verified"] * 12)

    record = verilays.trusted("book")

    assert not record
    assert record.reason == "new: checked 12 times, needs 50"


def test_a_tool_with_no_actions_is_new(db):
    assert verilays.trusted("never_called").reason == "new: checked 0 times, needs 50"


@pytest.mark.parametrize("status", ["mismatch", "missing", "failed"])
def test_one_failure_loses_trust_and_the_reason_names_the_action(db, status):
    history(db, "book", ["verified"] * 50, start=2 * HOUR)
    failure = seed(db, "book", status, seconds_ago=HOUR)

    record = verilays.trusted("book")

    assert record.state == "not_trusted"
    assert record.reason.startswith(f"{status} on ")
    assert record.reason.endswith(f"action {str(failure)[:8]}: 1 failure in the last 50, allows 0")
    assert record.last_failure["action_id"] == str(failure)


def test_a_verified_duplicate_is_a_failure(db):
    [first] = history(db, "book", ["verified"], start=2 * HOUR)
    seed(db, "book", "verified", duplicate_of=first, seconds_ago=HOUR)

    record = verilays.trusted("book")

    assert record.state == "not_trusted"
    assert record.last_failure["status"] == "duplicate"


def test_a_new_tool_that_already_failed_is_not_trusted(db):
    history(db, "book", ["verified", "mismatch", "verified"])

    assert verilays.trusted("book").state == "not_trusted"


def test_fifty_clean_actions_after_a_failure_earn_trust_back(db):
    seed(db, "book", "mismatch", seconds_ago=2 * HOUR)
    history(db, "book", ["verified"] * 50)

    record = verilays.trusted("book")

    assert record.state == "trusted"
    assert record.last_failure is None  # it fell out of the window


def test_clean_since_starts_after_the_newest_failure(db):
    ids = history(db, "book", ["verified", "mismatch", "verified", "verified"])
    started = db.execute("SELECT created_at FROM verilays_actions WHERE action_id = %s", (ids[2],)).fetchone()

    assert verilays.trusted("book").clean_since == started["created_at"].isoformat()


def test_ambiguous_expired_and_check_error_are_unknown_and_move_nothing(db):
    history(db, "book", ["verified"] * 50, start=2 * HOUR)
    history(db, "book", ["ambiguous", "expired", "check_error"])

    record = verilays.trusted("book")

    assert (record.state, record.clean, record.failures, record.unknown) == ("trusted", 50, 0, 3)


def test_verdicts_that_can_still_change_are_left_out(db):
    # Just recorded: inside the deadline, so a verified can turn ambiguous and a mismatch verified_late.
    for status in ["pending", "verified", "mismatch", "missing"]:
        seed(db, "book", status)

    record = verilays.trusted("book")

    assert (record.state, record.clean, record.failures) == ("new", 0, 0)


def test_one_tools_failures_do_not_count_against_another(db):
    history(db, "book", ["verified"] * 50)
    history(db, "refund", ["mismatch"])

    assert verilays.trusted("book")
    assert not verilays.trusted("refund")


def test_without_init_the_answer_is_not_trusted(monkeypatch):
    monkeypatch.setattr(verilays, "_dsn", None)

    assert verilays.trusted("book").reason == "not trusted: verilays.init(dsn) was never called"


@pytest.mark.parametrize("timeout", ["soon", "500ms", None])
def test_a_bad_timeout_answers_not_trusted_without_raising(db, timeout):
    record = verilays.trusted("book", timeout=timeout)

    assert record.state == "not_trusted"
    assert "timeout must look like" in record.reason


def test_an_unreachable_store_answers_not_trusted(monkeypatch):
    monkeypatch.setattr(verilays, "_dsn", "postgresql://verilays:verilays@localhost:1/verilays")

    assert verilays.trusted("book").reason == "not trusted: couldn't read the history"


def test_a_store_slower_than_the_timeout_answers_not_trusted_in_time(db):
    with psycopg.connect(DSN) as holder:
        holder.execute("LOCK TABLE verilays_actions IN ACCESS EXCLUSIVE MODE")
        started = time.monotonic()

        record = verilays.trusted("book", timeout="1s")

        assert time.monotonic() - started < 2
    assert record.reason == "not trusted: couldn't read the history"


def test_the_report_opens_with_the_same_record_per_tool(db, monkeypatch):
    history(db, "book", ["verified"] * 50)
    history(db, "refund", ["mismatch"])
    history(db, "cancel", ["verified", "expired"])

    output = report(monkeypatch)
    lines = output.splitlines()

    assert lines[:2] == ["Trust", "51 of 52 clean across 3 tools: 1 trusted, 1 not trusted, 1 new"]
    assert lines[2].split() == ["book", "trusted", "50/50", "50", "of", "the", "last", "50", "clean"]
    assert lines[3].startswith("cancel") and "1/1, 1 unknown" in lines[3]
    assert lines[3].endswith("checked 1 time, needs 50")
    assert verilays.trusted("refund").reason in lines[4]
    assert output.index("Trust") < output.index("Needs attention")
