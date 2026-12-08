"""The sealed chain, driven the way a vendor and a client use it: a worker pass, then
`verilays proof` and `verilays verify`.
"""
import json

import psycopg
from click.testing import CliRunner

import verilays
from tests.conftest import DSN
from tests.test_webhook import webhook  # noqa: F401 - a fixture
from tests.test_worker import SECOND, book_tool, late_deadline, only_row
from verilays import chain
from verilays.checks import CheckResult
from verilays.cli import main
from verilays.worker import run_once


def cli(*args):
    return CliRunner().invoke(main, list(args), env={"VERILAYS_DSN": DSN})


def make_proof(tmp_path, action_id):
    path = tmp_path / f"{action_id}.json"
    result = cli("proof", str(action_id), "--out", str(path))
    assert result.exit_code == 0, result.output
    return path


def verify(path, *args):
    return CliRunner().invoke(main, ["verify", str(path), *args])


def actions(db):
    return db.execute("SELECT * FROM verilays_actions ORDER BY created_at, action_id").fetchall()


def book_and_seal(db, times=1):
    """`times` bookings, checked and then sealed once their deadline passes. Returns their rows."""
    for room in range(times):
        book_tool()(room=room, start_time="10:00")
    run_once()
    run_once(now=actions(db)[-1]["deadline_at"])
    return actions(db)


def contents(proof):
    return [json.loads(entry["content"]) for entry in proof["entries"]]


def head_of(path):
    return json.loads(path.read_text())["entries"][-1]["hash"]


def test_a_verified_action_is_sealed_only_once_its_deadline_passes(bookings, tmp_path):
    book_tool()(room=4, start_time="10:00")
    row = only_row(bookings)

    run_once(now=row["deadline_at"] - SECOND)
    early = cli("proof", str(row["action_id"]), "--out", str(tmp_path / "early.json"))
    run_once(now=row["deadline_at"])
    result = verify(make_proof(tmp_path, row["action_id"]))

    assert early.exit_code != 0
    assert "isn't sealed yet" in early.output
    assert result.exit_code == 0, result.output
    assert str(row["action_id"]) in result.output
    assert "create_booking" in result.output
    assert "Verified: the record is in the system" in result.output
    assert f"verilays {only_row(bookings)['checker_version']}" in result.output


def test_a_missing_action_is_sealed_only_once_its_late_window_ends(bookings, tmp_path):
    book_tool(writes=False)(room=4, start_time="10:00")
    row = only_row(bookings)

    run_once(now=row["deadline_at"])
    early = cli("proof", str(row["action_id"]), "--out", str(tmp_path / "early.json"))
    run_once(now=late_deadline(row))
    result = verify(make_proof(tmp_path, row["action_id"]))

    assert early.exit_code != 0
    assert result.exit_code == 0, result.output
    assert "Missing:" in result.output


def test_a_tool_that_raised_is_sealed_on_the_next_pass(db, tmp_path):
    import verilays

    @verilays.action(tool_name="refund", system="test", verify=lambda p, r, c: None)
    def refund():
        raise RuntimeError("boom")

    try:
        refund()
    except RuntimeError:
        pass

    run_once()
    result = verify(make_proof(tmp_path, only_row(db)["action_id"]))

    assert result.exit_code == 0, result.output
    assert "Failed: the tool raised an error" in result.output


def test_verdicts_already_final_are_sealed_oldest_first(bookings, tmp_path, monkeypatch):
    monkeypatch.setattr(chain, "BATCH_SIZE", 2)  # three verdicts, so more than one batch
    # A store from before the chain existed: the verdicts are final and the table isn't there.
    for room in range(3):
        book_tool()(room=room, start_time="10:00")
    run_once()
    bookings.execute("DROP TABLE verilays_chain")
    rows = actions(bookings)

    run_once(now=rows[-1]["deadline_at"])
    proof = json.loads(make_proof(tmp_path, rows[0]["action_id"]).read_text())

    assert [content["action_id"] for content in contents(proof)] == [str(row["action_id"]) for row in rows]
    assert [content["seq"] for content in contents(proof)] == [1, 2, 3]


def test_a_proof_starts_at_its_action_and_reaches_the_head(bookings, tmp_path):
    rows = book_and_seal(bookings, times=3)

    first = json.loads(make_proof(tmp_path, rows[0]["action_id"]).read_text())
    second = make_proof(tmp_path, rows[1]["action_id"])
    proof = json.loads(second.read_text())

    assert [content["seq"] for content in contents(proof)] == [2, 3]
    assert proof["previous_hash"] == first["entries"][0]["hash"]
    assert proof["entries"][-1]["hash"] == first["entries"][-1]["hash"]
    assert verify(second).exit_code == 0


def test_a_head_received_later_confirms_the_verdict_is_under_it(bookings, tmp_path):
    rows = book_and_seal(bookings, times=2)
    path = make_proof(tmp_path, rows[0]["action_id"])

    result = verify(path, "--head", head_of(path).upper())

    assert result.exit_code == 0, result.output
    assert "sealed under the head you gave" in result.output


def test_a_chain_rebuilt_without_one_verdict_fails_against_a_head_held_before(bookings, tmp_path):
    rows = book_and_seal(bookings, times=3)
    held = head_of(make_proof(tmp_path, rows[0]["action_id"]))

    bookings.execute("DELETE FROM verilays_actions WHERE action_id = %s", (rows[1]["action_id"],))
    bookings.execute("DELETE FROM verilays_chain")
    run_once(now=rows[-1]["deadline_at"])
    result = verify(make_proof(tmp_path, rows[0]["action_id"]), "--head", held)

    assert result.exit_code != 0
    assert "the head you gave isn't in this proof" in result.output


def test_a_chain_entry_edited_in_the_store_fails_naming_it(bookings, tmp_path):
    rows = book_and_seal(bookings, times=3)

    bookings.execute("UPDATE verilays_chain SET content = replace(content, '\"verified\"', '\"mismatch\"')"
                     " WHERE seq = 2")
    result = verify(make_proof(tmp_path, rows[0]["action_id"]))

    assert result.exit_code != 0
    assert "entry 2 was changed after it was sealed" in result.output


def test_an_entry_deleted_from_the_store_fails_as_missing(bookings, tmp_path):
    rows = book_and_seal(bookings, times=3)

    bookings.execute("DELETE FROM verilays_chain WHERE seq = 2")
    result = verify(make_proof(tmp_path, rows[0]["action_id"]))

    assert result.exit_code != 0
    assert "entry 2 is missing or out of order" in result.output


def test_editing_the_action_row_changes_no_proof(bookings, tmp_path):
    rows = book_and_seal(bookings)

    bookings.execute("UPDATE verilays_actions SET status = 'mismatch'")
    result = verify(make_proof(tmp_path, rows[0]["action_id"]))

    assert result.exit_code == 0, result.output
    assert "Verified:" in result.output


def test_a_sealing_error_leaves_checks_and_failure_messages_running(bookings, webhook, tmp_path):  # noqa: F811
    book_tool(writes=False)(room=4, start_time="10:00")
    row = only_row(bookings)
    bookings.execute("ALTER TABLE verilays_chain ADD CONSTRAINT refuses_all CHECK (seq < 0)")

    run_once(now=late_deadline(row))

    assert only_row(bookings)["status"] == "missing"
    assert webhook.statuses() == ["missing"]

    bookings.execute("ALTER TABLE verilays_chain DROP CONSTRAINT refuses_all")
    run_once(now=late_deadline(row) + SECOND)

    assert verify(make_proof(tmp_path, row["action_id"])).exit_code == 0


def test_a_worker_with_an_earlier_clock_leaves_a_sealed_verdict_alone(bookings):
    rows = book_and_seal(bookings)
    bookings.execute("DELETE FROM bookings")  # a check would now call it ambiguous

    run_once(now=rows[0]["deadline_at"] - SECOND)

    assert only_row(bookings)["status"] == "verified"


def test_a_verdict_another_worker_is_checking_is_sealed_only_once_it_lets_go(bookings, tmp_path):
    book_tool()(room=4, start_time="10:00")
    run_once()
    row = only_row(bookings)

    with psycopg.connect(DSN) as other:
        other.execute("SELECT * FROM verilays_actions FOR UPDATE")
        run_once(now=row["deadline_at"])
        held = cli("proof", str(row["action_id"]), "--out", str(tmp_path / "held.json"))
    run_once(now=row["deadline_at"])

    assert "isn't sealed yet" in held.output
    assert verify(make_proof(tmp_path, row["action_id"])).exit_code == 0


def test_proof_takes_the_short_id_the_report_shows(bookings, tmp_path):
    rows = book_and_seal(bookings)

    proof = json.loads(make_proof(tmp_path, str(rows[0]["action_id"])[:8]).read_text())

    assert proof["action_id"] == str(rows[0]["action_id"])


def test_a_short_id_shared_by_two_actions_asks_for_more(bookings, tmp_path):
    rows = book_and_seal(bookings, times=2)
    shared = "abcdabcd"
    for row, rest in zip(rows, ("-0000-4000-8000-000000000001", "-0000-4000-8000-000000000002")):
        bookings.execute("UPDATE verilays_actions SET action_id = %s WHERE action_id = %s",
                         (shared + rest, row["action_id"]))

    result = cli("proof", shared, "--out", str(tmp_path / "p.json"))

    assert result.exit_code != 0
    assert "more than one action id starts with abcdabcd" in result.output


def test_proof_of_an_unknown_action_is_a_clear_error(db, tmp_path):
    unknown = cli("proof", "00000000-0000-0000-0000-000000000000", "--out", str(tmp_path / "p.json"))
    not_an_id = cli("proof", "booking-412", "--out", str(tmp_path / "p.json"))

    assert unknown.exit_code != 0
    assert "no action 00000000-0000-0000-0000-000000000000" in unknown.output
    assert not_an_id.exit_code != 0
    assert "booking-412 isn't an action id" in not_an_id.output
    assert not (tmp_path / "p.json").exists()


def test_proof_takes_a_sqlalchemy_url(bookings, tmp_path):
    [row] = book_and_seal(bookings)

    result = CliRunner().invoke(main, ["proof", str(row["action_id"]), "--out", str(tmp_path / "p.json")],
                                env={"VERILAYS_DSN": DSN.replace("postgresql://", "postgresql+psycopg://")})

    assert result.exit_code == 0, result.output


def test_proof_with_an_unreadable_url_never_shows_it(tmp_path):
    result = CliRunner().invoke(main, ["proof", "00000000-0000-0000-0000-000000000000"],
                                env={"VERILAYS_DSN": "postgresql://verilays:s3cret%zz@localhost:1/store"})

    assert result.exit_code != 0
    assert "VERILAYS_DSN" in result.output
    assert "s3cret" not in result.output + repr(result.exception)


def test_a_proof_names_the_fields_that_differed_but_not_what_the_record_held(bookings, tmp_path, monkeypatch):
    monkeypatch.setenv("VERILAYS_POSTGRES", DSN)
    other = bookings.execute("INSERT INTO bookings (room, start_time) VALUES (7, '16:45') RETURNING id").fetchone()["id"]

    @verilays.action.postgres("move_booking", table="bookings", lookup_field="id", fields_to_compare=["room"])
    def move_booking(id, room):
        return {"id": id}  # another customer's booking: nothing was written

    move_booking(id=other, room=3)
    row = only_row(bookings)
    run_once(now=late_deadline(row))
    path = make_proof(tmp_path, row["action_id"])
    [entry] = contents(json.loads(path.read_text()))
    result = verify(path)

    assert entry["evidence"] == {"key": {"id": other}, "differed": ["room"]}
    assert "room: differed from what was expected" in result.output
    assert f"Looked up id={other}" in result.output
    # The vendor still sees the values, in the action's own row.
    assert only_row(bookings)["evidence"]["diff"] == {"room": {"expected": 3, "got": "7"}}


def test_nothing_a_custom_check_read_reaches_the_proof(db, tmp_path):
    def check(params, result, row):
        return CheckResult.mismatch(key={"owner": "Yossi Cohen"}, address="12 Herzl St",
                                    late_by_seconds="Yossi Cohen",
                                    diff={"note": {"expected": "door", "got": "ring Yossi twice"}})

    @verilays.action("set_note", system="shop", verify=check)
    def set_note():
        pass

    set_note()
    row = only_row(db)
    run_once(now=late_deadline(row))
    path = make_proof(tmp_path, row["action_id"])

    assert contents(json.loads(path.read_text()))[0]["evidence"] == {"differed": ["note"]}
    assert "Yossi" not in path.read_text() and "Herzl" not in path.read_text()
