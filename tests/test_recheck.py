"""A sealed verdict that changes afterwards: added to the chain and announced, never rewritten."""
import json
import os

import verilays
from tests.test_chain import book_and_seal, contents, make_proof, verify
from tests.test_webhook import webhook  # noqa: F401 - a fixture
from tests.test_worker import SECOND, book_tool, late_deadline, only_row
from verilays.store import VERDICT_MARK
from verilays.worker import run_once


def checked_again(db, status="mismatch", version="9.9.9"):
    """What a rerun by a newer verilays leaves on the row: its verdict, marked as the worker's own."""
    db.execute("UPDATE verilays_actions SET status = %s, checker_version = %s, updated_at = now()",
               (status, version))
    db.execute(f"UPDATE verilays_actions a SET checked_as = {VERDICT_MARK}")


def edited_by_hand(db, status):
    db.execute("UPDATE verilays_actions SET status = %s, updated_at = now()", (status,))


def proof_of(tmp_path, row):
    return json.loads(make_proof(tmp_path, row["action_id"]).read_text())


def rechecks(webhook):
    return [body for body in webhook.received if body.get("event") == "recheck"]


def test_a_changed_verdict_gets_a_new_entry_and_the_old_one_stays(bookings, tmp_path):
    [row] = book_and_seal(bookings)
    original = proof_of(tmp_path, row)["entries"]

    checked_again(bookings)
    run_once(now=late_deadline(row))
    path = make_proof(tmp_path, row["action_id"])
    proof = json.loads(path.read_text())
    result = verify(path, "--head", original[0]["hash"])

    first, second = contents(proof)
    assert proof["entries"][0] == original[0]
    assert (first["kind"], first["status"], first["replaces"]) == ("verdict", "verified", None)
    assert (second["kind"], second["status"], second["replaces"]) == ("recheck", "mismatch", 1)
    assert (second["checker_version"], second["action_id"]) == ("9.9.9", first["action_id"])
    assert result.exit_code == 0, result.output
    before, after = result.output.split("Checked again (entry 2)")
    assert "Verified:" in before
    assert "Mismatch:" in after
    assert "by verilays 9.9.9" in after
    assert "added after the head you gave" in after


def test_each_further_change_replaces_the_entry_before_and_no_change_adds_nothing(bookings, tmp_path):
    [row] = book_and_seal(bookings)
    checked_again(bookings)
    run_once(now=late_deadline(row))
    bookings.execute("UPDATE verilays_actions SET updated_at = now()")  # touched, same verdict
    run_once(now=late_deadline(row) + SECOND)

    assert len(proof_of(tmp_path, row)["entries"]) == 2

    checked_again(bookings, status="verified", version="10.0.0")
    run_once(now=late_deadline(row) + 2 * SECOND)

    assert [c["replaces"] for c in contents(proof_of(tmp_path, row))] == [None, 1, 2]


def test_a_change_that_can_still_change_is_not_added_yet(bookings, tmp_path):
    [row] = book_and_seal(bookings)
    checked_again(bookings)

    run_once(now=late_deadline(row) - SECOND)
    assert len(proof_of(tmp_path, row)["entries"]) == 1

    run_once(now=late_deadline(row))
    assert len(proof_of(tmp_path, row)["entries"]) == 2


def test_a_row_set_back_to_pending_is_checked_again_and_the_result_added(bookings, tmp_path):
    [row] = book_and_seal(bookings)
    bookings.execute("DELETE FROM bookings")
    bookings.execute("UPDATE verilays_actions SET status = 'pending', updated_at = now()")

    run_once(now=late_deadline(row))

    assert [(c["kind"], c["status"]) for c in contents(proof_of(tmp_path, row))] == [
        ("verdict", "verified"), ("recheck", "missing")]


def test_a_recheck_stays_in_the_chain_the_verdict_is_in(bookings, tmp_path):
    with verilays.client("clinic-a"):
        book_tool()(room=1, start_time="10:00")
    run_once()
    row = only_row(bookings)
    run_once(now=row["deadline_at"])

    checked_again(bookings)
    bookings.execute("UPDATE verilays_actions SET client = 'clinic-b'")  # by hand
    run_once(now=late_deadline(row))

    assert [c["client"] for c in contents(proof_of(tmp_path, row))] == ["clinic-a", "clinic-a"]
    assert bookings.execute("SELECT DISTINCT client FROM verilays_chain").fetchall() == [{"client": "clinic-a"}]


def test_one_notice_is_sent_for_a_recheck(bookings, webhook, tmp_path):  # noqa: F811
    with verilays.client("clinic-a"):
        book_tool()(room=1, start_time="10:00")
    run_once()
    row = only_row(bookings)
    run_once(now=row["deadline_at"])
    old_version = only_row(bookings)["checker_version"]

    checked_again(bookings)
    run_once(now=late_deadline(row))
    run_once(now=late_deadline(row) + SECOND)

    [notice] = rechecks(webhook)
    short = str(row["action_id"])[:8]
    assert notice == {
        "event": "recheck",
        "text": f"create_booking action {short} for clinic-a was re-checked by verilays 9.9.9:"
                " was verified, now mismatch.",
        "client": "clinic-a",
        "action_id": str(row["action_id"]),
        "tool_name": "create_booking",
        "previous_status": "verified",
        "status": "mismatch",
        "previous_checker_version": old_version,
        "checker_version": "9.9.9",
        "chain_entry": {"seq": 2, "hash": proof_of(tmp_path, row)["entries"][1]["hash"]},
    }


def test_a_refused_notice_is_sent_again_until_the_webhook_takes_it(bookings, webhook):  # noqa: F811
    [row] = book_and_seal(bookings)
    webhook.refuses = "recheck"
    checked_again(bookings)
    run_once(now=late_deadline(row))
    assert len(rechecks(webhook)) == 1

    webhook.refuses = None
    webhook.received.clear()
    run_once(now=late_deadline(row) + SECOND)
    run_once(now=late_deadline(row) + 2 * SECOND)

    [notice] = rechecks(webhook)
    assert "for " not in notice["text"]  # no client to name
    assert notice["client"] is None


def test_a_recheck_made_with_no_webhook_is_announced_once_one_is_set(
        bookings, webhook, monkeypatch):  # noqa: F811
    url = os.environ["VERILAYS_WEBHOOK_URL"]
    monkeypatch.delenv("VERILAYS_WEBHOOK_URL")
    [row] = book_and_seal(bookings)
    checked_again(bookings)
    run_once(now=late_deadline(row))
    assert webhook.received == []

    monkeypatch.setenv("VERILAYS_WEBHOOK_URL", url)
    run_once(now=late_deadline(row) + SECOND)

    assert len(rechecks(webhook)) == 1


def test_a_verdict_that_turns_into_a_failure_points_its_alert_at_the_new_entry(
        bookings, webhook, tmp_path):  # noqa: F811
    [row] = book_and_seal(bookings)
    checked_again(bookings)

    run_once(now=late_deadline(row))

    [alert] = [body for body in webhook.received if "event" not in body]
    assert alert["status"] == "mismatch"
    assert alert["chain_entry"] == {"seq": 2, "hash": proof_of(tmp_path, row)["entries"][1]["hash"]}


def check_again(db):
    """Set the action back to pending, so the worker looks it up again, long after its deadline."""
    db.execute("UPDATE verilays_actions SET status = 'pending', updated_at = now()")


def test_checking_a_still_correct_verdict_again_does_not_call_it_late(bookings, tmp_path):
    [row] = book_and_seal(bookings)
    check_again(bookings)

    run_once(now=late_deadline(row))

    assert only_row(bookings)["status"] == "verified"
    assert len(proof_of(tmp_path, row)["entries"]) == 1


def test_a_record_put_right_again_was_still_seen_on_time(bookings, tmp_path):
    [row] = book_and_seal(bookings)
    bookings.execute("UPDATE bookings SET room = room + 1")
    check_again(bookings)
    run_once(now=late_deadline(row))
    bookings.execute("UPDATE bookings SET room = room - 1")
    check_again(bookings)

    run_once(now=late_deadline(row) + SECOND)

    assert [c["status"] for c in contents(proof_of(tmp_path, row))] == ["verified", "mismatch", "verified"]


def test_checking_a_late_verdict_again_keeps_how_late_it_was_first_seen(bookings, tmp_path):
    book_tool(writes=False)(room=4, start_time="10:00")  # says {"id": 999}, writes nothing yet
    row = only_row(bookings)
    run_once(now=row["deadline_at"])
    bookings.execute("INSERT INTO bookings (id, room, start_time) VALUES (999, 4, '10:00')")
    run_once(now=row["deadline_at"] + 5 * SECOND)
    check_again(bookings)

    run_once(now=late_deadline(row) + 3600 * SECOND)

    assert only_row(bookings)["evidence"]["late_by_seconds"] == 5
    assert len(proof_of(tmp_path, row)["entries"]) == 1


def test_an_edit_no_check_made_is_not_called_a_recheck(bookings, webhook, tmp_path):  # noqa: F811
    [row] = book_and_seal(bookings)

    edited_by_hand(bookings, "mismatch")
    run_once(now=late_deadline(row))
    path = make_proof(tmp_path, row["action_id"])
    result = verify(path)

    assert [c["kind"] for c in contents(json.loads(path.read_text()))] == ["verdict", "changed"]
    assert result.exit_code == 0, result.output
    assert "Changed without a new check (entry 2)" in result.output
    assert "Checked again" not in result.output
    assert result.output.count("checked  by verilays") == 1
    assert rechecks(webhook) == []
    [notice] = [body for body in webhook.received if body.get("event") == "changed_without_check"]
    assert notice["text"] == (f"create_booking action {str(row['action_id'])[:8]} was changed with no new check"
                              " by the worker: was verified, now mismatch.")


def test_an_edit_after_a_real_recheck_is_still_not_called_one(bookings, tmp_path):
    [row] = book_and_seal(bookings)
    bookings.execute("UPDATE verilays_actions SET status = 'pending', updated_at = now()")
    run_once(now=late_deadline(row))  # checked again, same verdict: nothing to add
    assert len(proof_of(tmp_path, row)["entries"]) == 1

    edited_by_hand(bookings, "missing")
    run_once(now=late_deadline(row) + SECOND)

    assert [c["kind"] for c in contents(proof_of(tmp_path, row))] == ["verdict", "changed"]
