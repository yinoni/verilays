import datetime
import http.server
import json
import threading

import psycopg
import pytest
from psycopg.types.json import Jsonb

import verilays
from tests.conftest import DSN
from verilays.checks import CheckResult
from verilays.worker import run_once
from tests.test_report import seed
from tests.test_worker import SECOND, book_tool, in_trace, late_deadline, only_row


class WebhookServer(http.server.ThreadingHTTPServer):
    """A local webhook that records each JSON body it gets, and answers with `answer`.

    Chain heads go in `heads`, everything else in `received`. `refuses` names an event, and `refused_clients` the clients, answered with an error.
    A redirect status points to a page that answers 200 to a GET, like a login page.
    """

    def __init__(self):
        super().__init__(("127.0.0.1", 0), WebhookHandler)
        self.received = []
        self.heads = []
        self.answer = 200
        self.refuses = None
        self.refused_clients = []

    def statuses(self):
        return [body["status"] for body in self.received]


class WebhookHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers["Content-Length"])
        body = json.loads(self.rfile.read(length))
        event = body.get("event")
        (self.server.heads if event == "chain_head" else self.server.received).append(body)
        refused = (event and event == self.server.refuses) or (
            event == "chain_head" and body["client"] in self.server.refused_clients)
        status = 500 if refused else self.server.answer
        self.send_response(status)
        if status in (301, 302, 303):
            self.send_header("Location", "/login")
        self.end_headers()

    def do_GET(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def webhook(monkeypatch):
    server = WebhookServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    monkeypatch.setenv("VERILAYS_WEBHOOK_URL", f"http://{host}:{port}/hook")
    yield server
    server.shutdown()
    server.server_close()


def test_missing_is_sent_once_when_the_late_window_ends_with_null_trace_ids(bookings, webhook):
    book_tool(writes=False)(room=4, start_time="10:00")  # says {"id": 999}, wrote nothing
    deadline = only_row(bookings)["deadline_at"]
    late = late_deadline(only_row(bookings))

    run_once(now=deadline - SECOND)
    assert webhook.received == []

    run_once(now=deadline)
    assert only_row(bookings)["status"] == "missing"
    assert webhook.received == []  # not final yet: the late window could still find the write

    run_once(now=late)
    run_once(now=late + SECOND)

    [body] = webhook.received
    assert body["status"] == "missing"
    assert body["tool_name"] == "create_booking"
    assert body["action_id"] == str(only_row(bookings)["action_id"])
    assert body["params"] == {"room": 4, "start_time": "10:00"}
    assert body["evidence"] == {"key": {"id": 999}}
    assert body["run_id"] is None
    assert body["span_id"] is None
    assert only_row(bookings)["notified"]


def test_action_in_a_trace_sends_its_trace_and_span(bookings, webhook):
    book_tool(writes=False)(room=4, start_time="10:00")
    in_trace(bookings)

    run_once(now=late_deadline(only_row(bookings)))

    [body] = webhook.received
    assert body["run_id"] == "a" * 32
    assert body["span_id"] == "b" * 16


def test_mismatch_is_sent_only_once_its_late_window_passes(bookings, webhook):
    book_tool()(room=4, start_time="10:00")
    bookings.execute("UPDATE bookings SET room = 9")
    deadline = only_row(bookings)["deadline_at"]
    late = late_deadline(only_row(bookings))

    run_once(now=deadline - 30 * SECOND)
    assert only_row(bookings)["status"] == "mismatch"
    assert webhook.received == []

    run_once(now=deadline)
    assert webhook.received == []  # the late window could still see the write corrected

    run_once(now=late)
    run_once(now=late + SECOND)

    assert webhook.statuses() == ["mismatch"]
    assert webhook.received[0]["evidence"]["diff"] == {"room": {"expected": 4, "got": "9"}}


def test_a_write_found_in_the_late_window_is_never_sent(bookings, webhook):
    book_tool(writes=False)(room=4, start_time="10:00")
    deadline = only_row(bookings)["deadline_at"]
    late = late_deadline(only_row(bookings))

    run_once(now=deadline)
    assert only_row(bookings)["status"] == "missing"

    bookings.execute("INSERT INTO bookings (id, room, start_time) VALUES (999, 4, '10:00')")
    run_once(now=deadline + 30 * SECOND)
    run_once(now=late + SECOND)

    assert only_row(bookings)["status"] == "verified_late"
    assert webhook.received == []


def test_mismatch_fixed_before_the_deadline_is_never_sent(bookings, webhook):
    book_tool()(room=4, start_time="10:00")
    bookings.execute("UPDATE bookings SET room = 9")
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline - 30 * SECOND)
    bookings.execute("UPDATE bookings SET room = 4")
    run_once(now=deadline - 20 * SECOND)
    run_once(now=deadline)

    assert only_row(bookings)["status"] == "verified"
    assert webhook.received == []


def test_ambiguous_is_sent_right_away_before_the_deadline(bookings, webhook):
    book_tool()(room=4, start_time="10:00")
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline - 30 * SECOND)
    bookings.execute("UPDATE bookings SET room = 9")
    run_once(now=deadline - 20 * SECOND)

    assert webhook.statuses() == ["ambiguous"]


def test_expired_is_sent(db, webhook):
    @verilays.action(tool_name="notify", system="crm", verify=lambda p, r, c: 1 / 0)
    def notify():
        return None

    notify()

    run_once(now=late_deadline(only_row(db)))

    [body] = webhook.received
    assert body["status"] == "expired"
    assert body["error"]


def test_verified_is_never_sent(bookings, webhook):
    book_tool()(room=4, start_time="10:00")
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline - SECOND)
    run_once(now=late_deadline(only_row(bookings)) + SECOND)

    assert only_row(bookings)["status"] == "verified"
    assert webhook.received == []


def test_down_webhook_is_tried_once_per_pass_and_sent_when_it_is_back(bookings, webhook):
    book_tool(writes=False)(room=1, start_time="10:00")
    book_tool(writes=False)(room=2, start_time="10:00")
    late = max(late_deadline(r) for r in bookings.execute("SELECT * FROM verilays_actions"))
    webhook.answer = 500

    run_once(now=late)

    # The checks still ran; only the first send was tried.
    statuses = [r["status"] for r in bookings.execute("SELECT status FROM verilays_actions")]
    assert statuses == ["missing", "missing"]
    assert len(webhook.received) == 1

    webhook.answer = 200
    webhook.received.clear()
    run_once(now=late + SECOND)

    assert webhook.statuses() == ["missing", "missing"]
    notified = [r["notified"] for r in bookings.execute("SELECT notified FROM verilays_actions")]
    assert notified == [True, True]


def test_without_a_webhook_url_nothing_is_marked_notified(bookings, monkeypatch):
    monkeypatch.delenv("VERILAYS_WEBHOOK_URL", raising=False)
    book_tool(writes=False)(room=4, start_time="10:00")

    run_once(now=only_row(bookings)["deadline_at"])

    row = only_row(bookings)
    assert row["status"] == "missing"
    assert not row["notified"]


def test_every_failure_status_is_sent(bookings, webhook):
    for status in ("missing", "mismatch", "ambiguous", "expired"):
        book_tool(writes=False)(room=4, start_time="10:00")
        bookings.execute("UPDATE verilays_actions SET status = %s, deadline_at = now() WHERE status = 'pending'",
                         (status,))

    run_once(now=datetime.datetime.now(datetime.timezone.utc) + SECOND)

    assert sorted(webhook.statuses()) == ["ambiguous", "expired", "mismatch", "missing"]


def settled(db, tool, status, seconds_ago, **rule):
    """A final verdict under a rule of two actions, its failure message already sent."""
    action_id = seed(db, tool, status, seconds_ago=seconds_ago)
    db.execute("UPDATE verilays_actions SET notified = true, trust = %s WHERE action_id = %s",
               (Jsonb({"needs": 2, **rule}), action_id))
    return action_id


def test_the_first_pass_saves_each_tools_state_without_a_message(db, webhook):
    settled(db, "issue_refund", "mismatch", seconds_ago=3600)

    run_once()
    run_once()

    assert webhook.received == []


def test_a_tool_that_appears_later_and_already_failed_is_announced(db, webhook):
    run_once()  # the worker is watching before the tool exists
    settled(db, "issue_refund", "failed", seconds_ago=3600)

    run_once()
    run_once()

    assert [(b["previous_state"], b["state"]) for b in webhook.received] == [("new", "not_trusted")]


def test_losing_trust_is_sent_once_and_says_why_and_what_it_was(db, webhook):
    settled(db, "issue_refund", "verified", seconds_ago=3602)
    settled(db, "issue_refund", "verified", seconds_ago=3601)
    run_once()
    failure = settled(db, "issue_refund", "mismatch", seconds_ago=3600)

    run_once()
    run_once()

    [body] = webhook.received
    assert (body["event"], body["tool_name"]) == ("trust_changed", "issue_refund")
    assert (body["previous_state"], body["state"]) == ("trusted", "not_trusted")
    assert (body["clean"], body["failures"], body["needs"]) == (1, 1, 2)
    assert body["last_failure"]["action_id"] == str(failure)
    assert body["text"].startswith("issue_refund lost trust: mismatch on ")
    assert body["text"].endswith(f"action {str(failure)[:8]}: 1 failure in the last 2, allows 0."
                                 " It was trusted, 2 of the last 2 clean.")


@pytest.mark.parametrize("status, state, text", [
    ("verified", "trusted", "book is trusted: 2 of the last 2 clean. It was new."),
    ("failed", "not_trusted", "book is not trusted: failed on "),
])
def test_a_new_tool_is_announced_when_it_earns_trust_or_fails(db, webhook, status, state, text):
    settled(db, "book", "verified", seconds_ago=3601)
    run_once()
    settled(db, "book", status, seconds_ago=3600)

    run_once()

    [body] = webhook.received
    assert (body["previous_state"], body["state"]) == ("new", state)
    assert body["text"].startswith(text)


def test_a_trusted_tool_whose_count_restarts_is_announced_as_losing_trust(db, webhook):
    settled(db, "book", "verified", seconds_ago=3602)
    settled(db, "book", "verified", seconds_ago=3601)
    run_once()
    today = datetime.datetime.now(datetime.timezone.utc).isoformat()
    settled(db, "book", "verified", seconds_ago=0, since=today)  # not final yet, but its rule applies

    run_once()

    [body] = webhook.received
    assert (body["previous_state"], body["state"]) == ("trusted", "new")
    assert body["text"].startswith("book lost trust: checked 0 times since ")


def test_a_change_the_webhook_refused_is_sent_on_the_next_pass(db, webhook):
    settled(db, "book", "verified", seconds_ago=3601)
    run_once()
    settled(db, "book", "mismatch", seconds_ago=3600)
    webhook.answer = 500
    run_once()
    webhook.answer = 200
    webhook.received.clear()

    run_once()
    run_once()

    assert [(b["previous_state"], b["state"]) for b in webhook.received] == [("new", "not_trusted")]


def test_a_down_webhook_costs_one_try_per_pass_for_failures_and_trust_together(db, webhook):
    for tool in ("book", "cancel"):
        settled(db, tool, "verified", seconds_ago=3601)
    run_once()
    for tool in ("book", "cancel"):
        settled(db, tool, "mismatch", seconds_ago=3600)
    db.execute("UPDATE verilays_actions SET notified = false WHERE status = 'mismatch'")
    webhook.answer = 500

    run_once()

    assert len(webhook.received) == 1


def test_a_change_another_worker_is_sending_is_left_to_it(db, webhook):
    settled(db, "book", "verified", seconds_ago=3601)
    run_once()
    settled(db, "book", "mismatch", seconds_ago=3600)

    with psycopg.connect(DSN) as other:
        other.execute("SELECT * FROM verilays_trust FOR UPDATE")
        run_once()

    assert webhook.received == []


def test_a_broken_trust_table_still_lets_failure_messages_through(db, webhook, caplog):
    db.execute("DROP TABLE verilays_trust")
    db.execute("CREATE TABLE verilays_trust (something_else int)")
    seed(db, "book", "ambiguous", seconds_ago=3600, evidence={"key": {"id": 1}})

    run_once()

    assert webhook.statuses() == ["ambiguous"]
    assert "trust changes not checked this pass" in caplog.text
