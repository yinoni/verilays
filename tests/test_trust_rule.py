"""The developer's own trust rule: trust={"needs", "allowed_failures", "since"} on a decorator."""
import asyncio
import datetime
import logging
import time

import psycopg
import pytest

import verilays
from tests.conftest import DSN
from tests.test_report import report, seed
from tests.test_trust import HOUR, history
from verilays.worker import run_once

NOW = datetime.datetime.now(datetime.timezone.utc)


def declare(name="book", **trust):
    """Decorate a tool with a rule, as the app does when it loads; returns the tool."""
    @verilays.action(name, system="x", verify=lambda params, result, row: None, trust=trust)
    def tool():
        return "done"

    return tool


def saved_rule(db, tool="book"):
    return db.execute("SELECT trust FROM verilays_actions WHERE action_type = %s ORDER BY created_at DESC LIMIT 1",
                      (tool,)).fetchone()["trust"]


def test_needs_sets_how_many_actions_earn_trust(db):
    declare(needs=3)
    history(db, "book", ["verified"] * 2)
    assert verilays.trusted("book").reason == "new: checked 2 times, needs 3"

    history(db, "book", ["verified"], start=HOUR - 10)

    assert verilays.trusted("book").reason == "3 of the last 3 clean"


def test_allowed_failures_keeps_trust_at_the_limit_and_loses_it_one_over(db):
    declare(needs=5, allowed_failures=1)
    history(db, "book", ["verified"] * 4 + ["mismatch"], start=2 * HOUR)
    at_the_limit = verilays.trusted("book")

    history(db, "book", ["missing"])
    over = verilays.trusted("book")

    assert (at_the_limit.state, at_the_limit.reason) == ("trusted", "4 of the last 5 clean")
    assert over.state == "not_trusted"
    assert over.reason.endswith("2 failures in the last 5, allows 1")


def test_old_failures_leave_the_window_and_trust_comes_back(db):
    declare(needs=3, allowed_failures=1)
    history(db, "book", ["mismatch", "mismatch"], start=2 * HOUR)
    history(db, "book", ["verified", "verified"])

    assert verilays.trusted("book").state == "trusted"  # one of the two failures fell out


def test_since_ignores_everything_before_it(db):
    history(db, "book", ["mismatch"] * 3, start=3 * 24 * HOUR)
    history(db, "book", ["verified", "verified"])
    yesterday = NOW - datetime.timedelta(days=1)
    declare(needs=3, since=yesterday.isoformat())

    record = verilays.trusted("book")

    assert (record.state, record.clean, record.failures) == ("new", 2, 0)
    assert record.reason == f"new: checked 2 times since {yesterday.day} {yesterday:%b}, needs 3"
    assert record.since == yesterday.isoformat()


@pytest.mark.parametrize("since", [
    "2000-01-01", "2000-01-01T12:00:00Z", "2000-01-01 12:00", datetime.date(2000, 1, 1),
    datetime.datetime(2000, 1, 1, 12, 0),
])
def test_since_takes_a_date_or_a_timestamp_and_reads_it_as_utc(db, since):
    declare(needs=1, since=since)
    history(db, "book", ["verified"])

    record = verilays.trusted("book")

    assert record.state == "trusted"
    assert record.since.startswith("2000-01-01T") and record.since.endswith("+00:00")


@pytest.mark.parametrize("since", ["0001-01-01", "9999-12-31T23:59:59Z", "0001-01-01T05:00:00+05:00"])
def test_a_since_at_the_edge_of_the_calendar_still_reads(db, monkeypatch, since):
    declare(since=since)()

    assert verilays.trusted("book").state == "new"
    assert "needs 50" in report(monkeypatch)


def test_a_since_in_the_future_counts_nothing(db):
    declare(since="2999-01-01")
    history(db, "book", ["verified", "mismatch", "expired"])

    record = verilays.trusted("book")

    assert (record.state, record.clean, record.failures, record.unknown) == ("new", 0, 0, 0)


def test_the_clean_run_does_not_reach_back_before_since(db):
    seed(db, "book", "verified", seconds_ago=3 * 24 * 3600)
    after = seed(db, "book", "verified", seconds_ago=7200)
    seed(db, "book", "verified", seconds_ago=3600)
    declare(needs=1, since=(NOW - datetime.timedelta(days=1)).isoformat())

    started = db.execute("SELECT created_at FROM verilays_actions WHERE action_id = %s", (after,)).fetchone()

    assert verilays.trusted("book").clean_since == started["created_at"].isoformat()


def test_unknowns_before_since_are_not_shown(db):
    history(db, "book", ["expired"], start=3 * 24 * HOUR)
    history(db, "book", ["expired"])
    declare(since=(NOW - datetime.timedelta(days=1)).isoformat())

    assert verilays.trusted("book").unknown == 1


def test_each_recorded_action_saves_the_rule_in_effect(db):
    declare(needs=7, since="2026-01-01")()

    assert saved_rule(db) == {"needs": 7, "allowed_failures": 0, "since": "2026-01-01T00:00:00+00:00"}


def test_a_tool_without_a_rule_saves_none(db):
    @verilays.action("book", system="x", verify=lambda params, result, row: None)
    def book():
        return "done"

    book()

    assert saved_rule(db) is None


def test_a_tool_that_raises_saves_the_rule_too(db):
    @verilays.action("book", system="x", verify=lambda params, result, row: None, trust={"needs": 2})
    def book():
        raise RuntimeError("down")

    with pytest.raises(RuntimeError):
        book()

    assert saved_rule(db)["needs"] == 2


def test_an_async_tool_saves_the_rule(db):
    @verilays.action("book", system="x", verify=lambda params, result, row: None, trust={"needs": 2})
    async def book():
        return "done"

    asyncio.run(book())

    assert saved_rule(db)["needs"] == 2


def test_every_decorator_takes_a_rule(db):
    rule = {"needs": 2}

    @verilays.action.postgres("a", table="bookings", lookup_field="id", trust=rule)
    def a(id):
        return {"id": id}

    @verilays.action.google_calendar("b", lookup_field="event_id", fields_to_compare=["start"], trust=rule)
    def b(event_id, start):
        return {"event_id": event_id}

    @verilays.action.custom("c", find=lambda key: None, lookup_field="id", trust=rule)
    def c(id):
        return {"id": id}

    @verilays.action.custom("d", verify=lambda params, result, row: None, trust=rule)
    def d(id):
        return {"id": id}

    @verilays.langgraph("e", system="x", verify=lambda params, result, row: None, trust=rule)
    def e(state):
        return {}

    @verilays.langgraph.postgres("f", table="bookings", lookup_field="id", trust=rule)
    def f(state):
        return {}

    @verilays.langgraph.google_calendar("g", lookup_field="event_id", fields_to_compare=["start"], trust=rule)
    def g(state):
        return {}

    @verilays.action.mysql("h", table="bookings", lookup_field="id", trust=rule)
    def h(id):
        return {"id": id}

    @verilays.langgraph.mysql("i", table="bookings", lookup_field="id", trust=rule)
    def i(state):
        return {}

    a(1), b("x", "2026-01-01T10:00:00Z"), c(1), d(1), e({}), f({"id": 1}), g({"event_id": "x", "start": "10"})
    h(1), i({"id": 1})

    rows = db.execute("SELECT action_type, trust FROM verilays_actions ORDER BY action_type").fetchall()
    assert [(row["action_type"], row["trust"]["needs"]) for row in rows] == [(name, 2) for name in "abcdefghi"]


@pytest.mark.parametrize("bad", [
    {"needs": 0}, {"needs": -5}, {"needs": "50"}, {"needs": 2.5}, {"needs": True}, {"needs": 10**30},
    {"allowed_failures": -1}, {"allowed_failures": "0"}, {"needs": 5, "allowed_failures": 5},
    {"since": "yesterday"}, {"since": 1733500000}, {"since": ""}, {"need": 5}, "50", 50, ["needs"],
    # Real timestamps that fall off the calendar once read as UTC.
    {"since": "0001-01-01T00:00:00+05:00"}, {"since": "9999-12-31T23:00:00-05:00"},
])
def test_a_bad_rule_falls_back_to_the_defaults_and_the_tool_is_still_checked(db, caplog, bad):
    with caplog.at_level(logging.WARNING, logger="verilays"):
        @verilays.action("book", system="x", verify=lambda params, result, row: None, trust=bad)
        def book():
            return "done"

    assert book() == "done"
    assert db.execute("SELECT status, trust FROM verilays_actions").fetchall() == [{"status": "pending", "trust": None}]
    assert "default trust rule" in caplog.text
    assert verilays.trusted("book").needs == 50


def test_the_app_uses_its_own_rule_until_the_store_catches_up(db, monkeypatch):
    tool = declare(needs=1)
    tool()
    db.execute("UPDATE verilays_actions SET status = 'verified', deadline_at = now() - interval '1 second'")
    declare(needs=9)  # redeployed with a stricter rule, no action since

    in_app = verilays.trusted("book")
    before = report(monkeypatch).splitlines()[1]
    declare(needs=9)()
    after = report(monkeypatch).splitlines()[1]

    assert in_app.needs == 9
    assert "trusted" in before and "1 of the last 1 clean" in before  # the report still reads the old rule
    assert "checked 1 time, needs 9" in after


def test_another_process_reads_the_newest_saved_rule(db):
    declare(needs=2)()
    declare(needs=4)()
    verilays.rules.clear()  # a process that doesn't decorate the tool

    assert verilays.trusted("book").needs == 4


def test_removing_the_rule_goes_back_to_the_defaults(db):
    declare(needs=2)()

    @verilays.action("book", system="x", verify=lambda params, result, row: None)
    def book():
        return "done"

    assert verilays.trusted("book").needs == 50  # at once in the app
    book()
    verilays.rules.clear()
    assert verilays.trusted("book").needs == 50  # and everywhere after the next action


def test_a_saved_rule_that_makes_no_sense_reads_as_the_defaults(db):
    history(db, "book", ["verified"])
    db.execute("""UPDATE verilays_actions SET trust = '{"needs": "many"}'""")

    assert verilays.trusted("book").needs == 50


def test_a_store_from_before_the_trust_column(db, monkeypatch):
    seed(db, "book", "verified", seconds_ago=HOUR)
    db.execute("ALTER TABLE verilays_actions DROP COLUMN trust")

    assert "checked 1 time, needs 50" in report(monkeypatch)  # a newer CLI, before the app restarts
    assert verilays.trusted("book").needs == 50

    verilays.init(DSN)
    declare(needs=1)()

    assert saved_rule(db)["needs"] == 1


def test_the_worker_adds_the_column_an_app_start_could_not(db):
    """An app that starts while a worker pass holds the table gives up on the upgrade after 2 seconds."""
    db.execute("ALTER TABLE verilays_actions DROP COLUMN trust")

    run_once()
    declare(needs=1)()

    assert saved_rule(db)["needs"] == 1


def test_a_worker_that_cannot_upgrade_yet_barely_holds_up_the_apps_writes(db):
    """While the upgrade waits for the table, every action the app records waits behind it."""
    db.execute("ALTER TABLE verilays_actions DROP COLUMN trust")
    with psycopg.connect(DSN) as other_worker:
        other_worker.execute("LOCK TABLE verilays_actions IN ROW SHARE MODE")  # mid-batch
        started = time.monotonic()

        run_once()

        assert time.monotonic() - started < 1


def test_a_tool_without_a_rule_is_still_recorded_when_the_column_cannot_be_added(db):
    db.execute("ALTER TABLE verilays_actions DROP COLUMN trust")

    @verilays.action("book", system="x", verify=lambda params, result, row: None)
    def book():
        return "done"

    book()

    assert db.execute("SELECT count(*) AS n FROM verilays_actions").fetchone()["n"] == 1


def test_a_tool_with_a_rule_is_still_recorded_when_the_column_cannot_be_added(db, caplog):
    db.execute("ALTER TABLE verilays_actions DROP COLUMN trust")

    with caplog.at_level(logging.WARNING, logger="verilays"):
        assert declare(needs=2)() == "done"

    assert db.execute("SELECT action_type, status FROM verilays_actions").fetchall() == [
        {"action_type": "book", "status": "pending"}]
    assert "without its trust rule" in caplog.text
