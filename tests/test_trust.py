import contextlib
import socket
import threading
import time

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

import verilays
from tests.conftest import DSN
from tests.test_report import report, seed
from verilays import store, trust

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


def recorded_at(db, action_id):
    row = db.execute("SELECT created_at FROM verilays_actions WHERE action_id = %s", (action_id,)).fetchone()
    return row["created_at"].isoformat()


@pytest.mark.parametrize("before, first_clean", [(["mismatch"], 1), ([], 0)])
def test_clean_since_reaches_back_past_the_actions_the_rule_looks_at(db, before, first_clean):
    ids = history(db, "book", before + ["verified"] * 60)  # the rule looks at the newest 50

    record = verilays.trusted("book")

    assert record
    assert record.clean_since == recorded_at(db, ids[first_clean])


def test_actions_recorded_at_the_same_moment_as_a_failure_still_read(db, monkeypatch):
    clean, failure = history(db, "book", ["verified", "mismatch"])
    verilays.rules["book"] = trust.Rule(needs=1)
    db.execute("UPDATE verilays_actions SET created_at = (SELECT min(created_at) FROM verilays_actions)")
    # The lower id is judged first, so the rule sees only the clean one.
    for old, new in ((clean, "00000000-0000-0000-0000-000000000001"), (failure, "00000000-0000-0000-0000-000000000002")):
        db.execute("UPDATE verilays_actions SET action_id = %s WHERE action_id = %s", (new, old))

    record = verilays.trusted("book")

    assert (record.state, record.clean_since) == ("trusted", recorded_at(db, "00000000-0000-0000-0000-000000000001"))


def test_ambiguous_expired_and_check_error_are_unknown_and_move_nothing(db):
    history(db, "book", ["verified"] * 50, start=2 * HOUR)
    history(db, "book", ["ambiguous", "expired", "check_error"])

    record = verilays.trusted("book")

    assert (record.state, record.clean, record.failures, record.unknown) == ("trusted", 50, 0, 3)
    assert record.waiting == 0  # a check_error is unknown, not waiting


def test_verdicts_that_can_still_change_are_left_out(db):
    # Just recorded: inside the deadline, so a verified can turn ambiguous and a mismatch verified_late.
    for status in ["pending", "verified", "mismatch", "missing"]:
        seed(db, "book", status)

    record = verilays.trusted("book")

    assert (record.state, record.clean, record.failures, record.waiting) == ("new", 0, 0, 4)


def test_the_report_says_how_many_actions_are_still_waiting_next_to_the_score(db, monkeypatch):
    history(db, "refund", ["verified", "verified"])
    seed(db, "refund", "mismatch")  # just recorded: it can still become a failure, or verified_late

    assert "2/2, 1 waiting" in report(monkeypatch).splitlines()[1]


def test_a_repeat_the_worker_could_not_check_is_waiting_because_it_will_count_as_a_failure(db):
    [first, *_] = history(db, "book", ["verified"] * 50, start=2 * HOUR)
    seed(db, "book", "check_error", duplicate_of=first, seconds_ago=HOUR)

    record = verilays.trusted("book")

    assert (record.state, record.unknown, record.waiting) == ("trusted", 0, 1)


def test_an_action_older_than_the_ones_judged_is_not_waited_for(db):
    seed(db, "book", "pending", seconds_ago=2 * HOUR)  # whatever it turns out to be, 50 newer ones are judged
    history(db, "book", ["verified"] * 50)

    assert verilays.trusted("book").waiting == 0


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


@pytest.mark.parametrize("timeout", ["99999999999999h", "3000000h", "600h"])
def test_a_huge_timeout_neither_raises_nor_hides_a_healthy_store(db, timeout):
    record = verilays.trusted("book", timeout=timeout)

    assert record.state in ("new", "not_trusted")
    assert record.state == "new" or "timeout must look like" in record.reason


def test_a_store_that_never_answers_leaves_no_thread_behind(monkeypatch):
    with socket.socket() as silent:  # accepts the connection, then says nothing
        silent.bind(("127.0.0.1", 0))
        silent.listen()
        monkeypatch.setattr(verilays, "_dsn", f"postgresql://u:p@127.0.0.1:{silent.getsockname()[1]}/db")
        before = set(threading.enumerate())

        verilays.trusted("book", timeout="1s")

        for reader in set(threading.enumerate()) - before:
            reader.join(5)
        assert set(threading.enumerate()) <= before


@contextlib.contextmanager
def freezing_store():
    """A way to the test store that lets the connection open, then goes silent at the first query."""
    server_at = conninfo_to_dict(DSN)
    sockets = []

    def pipe(source, target, freeze_on_query):
        with contextlib.suppress(OSError):
            while data := source.recv(65536):
                if freeze_on_query and data[:1] in (b"Q", b"P"):
                    return
                target.sendall(data)

    def serve(listener):
        with contextlib.suppress(OSError):
            while True:
                client, _ = listener.accept()
                server = socket.create_connection((server_at["host"], int(server_at["port"])))
                sockets.extend([client, server])
                for args in ((client, server, True), (server, client, False)):
                    threading.Thread(target=pipe, args=args, daemon=True).start()

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        threading.Thread(target=serve, args=(listener,), daemon=True).start()
        try:
            yield make_conninfo(DSN, host="127.0.0.1", port=listener.getsockname()[1], sslmode="disable")
        finally:
            for open_socket in sockets:
                open_socket.close()


def test_a_store_that_goes_silent_mid_query_leaves_no_read_waiting(db, monkeypatch):
    """A network that dies after the connection opens would otherwise hold the read until TCP gives up."""
    with freezing_store() as dsn:
        monkeypatch.setattr(verilays, "_dsn", dsn)
        before = set(threading.enumerate())

        record = verilays.trusted("book", timeout="1s")

        readers = [thread for thread in set(threading.enumerate()) - before if thread.name.endswith("(read)")]
        for reader in readers:
            reader.join(5)
        assert record.reason == "not trusted: couldn't read the history"
        assert not [reader for reader in readers if reader.is_alive()]


def test_options_in_the_dsn_are_kept(db, monkeypatch):
    db.execute("DROP SCHEMA IF EXISTS trust_app CASCADE")
    db.execute("CREATE SCHEMA trust_app")
    dsn = make_conninfo(DSN, options="-c search_path=trust_app")
    monkeypatch.setattr(verilays, "_dsn", None)
    verilays.init(dsn)
    store.insert_action(dsn, "book", "postgres", {}, None, status="failed")

    record = verilays.trusted("book")

    db.execute("DROP SCHEMA trust_app CASCADE")
    assert record.failures == 1


def test_the_report_opens_with_the_same_record_per_tool(db, monkeypatch):
    history(db, "book", ["verified"] * 50)
    history(db, "refund", ["mismatch"])
    history(db, "cancel", ["verified", "expired"])

    output = report(monkeypatch)
    lines = output.splitlines()

    assert lines[0] == "51 of 52 clean across 3 tools: 1 trusted, 1 not trusted, 1 new"
    assert lines[1].split() == ["book", "trusted", "50/50", "50", "of", "the", "last", "50", "clean"]
    assert lines[2].startswith("cancel") and "1/1, 1 unknown" in lines[2]
    assert lines[2].endswith("checked 1 time, needs 50")
    assert verilays.trusted("refund").reason in lines[3]
