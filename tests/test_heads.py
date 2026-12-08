"""Each client's head, its chain's latest fingerprint, sent through the webhook."""
import datetime
import json
import os

import pytest

import verilays
from tests.test_chain import actions, book_and_seal, contents, make_proof, verify
from tests.test_client import book_for, seal_all
from tests.test_webhook import webhook  # noqa: F401 - a fixture
from tests.test_worker import SECOND, book_tool, late_deadline, only_row
from verilays.worker import run_once

MINUTE = datetime.timedelta(minutes=1)


def first_head(db, webhook):
    """One verdict sealed and its head sent. Returns when."""
    book_tool()(room=1, start_time="10:00")
    run_once()
    sent_at = only_row(db)["deadline_at"]
    run_once(now=sent_at)
    assert [head["entries"] for head in webhook.heads] == [1]
    webhook.heads.clear()
    return sent_at


def test_each_client_gets_its_head_with_the_full_fingerprint(bookings, webhook, tmp_path):  # noqa: F811
    book_for("clinic-a", room=1)
    book_for("clinic-b", room=2)
    book_for("clinic-a", room=3)
    book_tool()(room=4, start_time="10:00")
    a_first, b_first = seal_all(bookings)[:2]

    heads = {head["client"]: head for head in webhook.heads}
    path = make_proof(tmp_path, a_first["action_id"])
    proof = json.loads(path.read_text())
    sealed = contents(proof)[-1]
    when = datetime.datetime.fromisoformat(sealed["final_at"])
    fingerprint = proof["entries"][-1]["hash"]

    assert len(webhook.heads) == 3
    assert heads["clinic-a"] == {
        "event": "chain_head",
        "client": "clinic-a",
        "head": fingerprint,
        "entries": 2,
        "final_at": sealed["final_at"],
        "text": f"clinic-a: 2 checks sealed. Latest fingerprint {fingerprint}, {when.day} {when:%b %H:%M} UTC.",
    }
    assert heads["clinic-b"]["text"].startswith("clinic-b: 1 check sealed.")
    assert heads[None]["text"].startswith("Calls with no client: 1 check sealed.")
    assert verify(path, "--head", heads["clinic-a"]["head"]).exit_code == 0
    assert verify(make_proof(tmp_path, b_first["action_id"]), "--head", heads["clinic-a"]["head"]).exit_code == 1


def test_a_chain_that_moved_waits_5_minutes_since_its_last_head(bookings, webhook):  # noqa: F811
    sent_at = first_head(bookings, webhook)
    book_tool()(room=2, start_time="10:00")
    run_once()

    run_once(now=sent_at + 5 * MINUTE - SECOND)
    assert webhook.heads == []

    run_once(now=sent_at + 5 * MINUTE)
    assert [head["entries"] for head in webhook.heads] == [2]


def test_a_quiet_chain_sends_its_head_again_after_an_hour(bookings, webhook):  # noqa: F811
    sent_at = first_head(bookings, webhook)

    run_once(now=sent_at + 60 * MINUTE - SECOND)
    assert webhook.heads == []

    run_once(now=sent_at + 60 * MINUTE)
    run_once(now=sent_at + 61 * MINUTE)
    assert [head["entries"] for head in webhook.heads] == [1]


def test_a_head_the_webhook_refused_is_sent_on_the_next_pass(bookings, webhook):  # noqa: F811
    book_tool()(room=1, start_time="10:00")
    run_once()
    deadline = only_row(bookings)["deadline_at"]
    webhook.answer = 500
    run_once(now=deadline)
    webhook.answer = 200
    webhook.heads.clear()

    run_once(now=deadline + SECOND)
    run_once(now=deadline + 2 * SECOND)

    assert [head["entries"] for head in webhook.heads] == [1]


def test_a_refused_head_stops_no_check_and_no_failure_message(bookings, webhook):  # noqa: F811
    webhook.refuses = "chain_head"
    book_tool(writes=False)(room=1, start_time="10:00")

    run_once(now=late_deadline(only_row(bookings)))

    assert only_row(bookings)["status"] == "missing"
    assert only_row(bookings)["notified"]
    assert webhook.statuses() == ["missing"]


def test_with_no_webhook_the_chain_is_built_and_the_head_goes_out_once_one_is_set(
        bookings, webhook, monkeypatch, tmp_path):  # noqa: F811
    url = os.environ["VERILAYS_WEBHOOK_URL"]
    monkeypatch.delenv("VERILAYS_WEBHOOK_URL")
    [row] = book_and_seal(bookings)

    assert verify(make_proof(tmp_path, row["action_id"])).exit_code == 0
    assert webhook.heads == []

    monkeypatch.setenv("VERILAYS_WEBHOOK_URL", url)
    run_once(now=row["deadline_at"] + SECOND)

    assert [head["entries"] for head in webhook.heads] == [1]


def test_a_failure_message_names_its_client_and_its_place_in_the_chain(bookings, webhook, tmp_path):  # noqa: F811
    with verilays.client("clinic-a"):
        book_tool(writes=False)(room=1, start_time="10:00")

    run_once(now=late_deadline(only_row(bookings)))

    [body] = webhook.received
    [entry] = json.loads(make_proof(tmp_path, only_row(bookings)["action_id"]).read_text())["entries"]
    assert body["client"] == "clinic-a"
    assert body["chain_entry"] == {"seq": 1, "hash": entry["hash"]}


def test_a_failure_that_could_not_be_sealed_is_still_sent(bookings, webhook):  # noqa: F811
    book_tool(writes=False)(room=1, start_time="10:00")
    bookings.execute("ALTER TABLE verilays_chain ADD CONSTRAINT refuses_all CHECK (seq < 0)")

    run_once(now=late_deadline(only_row(bookings)))

    [body] = webhook.received
    assert body["client"] is None
    assert body["chain_entry"] is None
    assert actions(bookings)[0]["notified"]


def test_one_clients_refused_head_does_not_hold_back_the_others(bookings, webhook):  # noqa: F811
    webhook.refused_clients = [None]  # the default chain goes first
    book_tool()(room=1, start_time="10:00")
    book_for("clinic-a", room=2)
    book_for("clinic-b", room=3)
    seal_all(bookings)
    webhook.heads.clear()
    webhook.refused_clients = []

    run_once(now=actions(bookings)[-1]["deadline_at"] + SECOND)

    # The other two were taken the first time, so only the refused one is still owed.
    assert [head["client"] for head in webhook.heads] == [None]


@pytest.mark.parametrize("status", [301, 302, 303])
def test_a_redirected_message_counts_as_not_sent(bookings, webhook, status):  # noqa: F811
    webhook.answer = status
    book_tool(writes=False)(room=1, start_time="10:00")
    late = late_deadline(only_row(bookings))
    run_once(now=late)

    assert not only_row(bookings)["notified"]

    webhook.answer = 200
    webhook.received.clear()
    webhook.heads.clear()
    run_once(now=late + SECOND)

    assert webhook.statuses() == ["missing"]
    assert [head["entries"] for head in webhook.heads] == [1]
