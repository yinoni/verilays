"""`verilays.client(...)`: which client a call belongs to, and a sealed chain of its own for each."""
import asyncio
import contextvars
import json
import logging
import threading
from contextlib import contextmanager

import psycopg
import pytest
from psycopg.rows import dict_row

import verilays
from tests.conftest import DSN
from tests.test_chain import actions, cli, contents, make_proof, verify
from tests.test_worker import book_tool
from verilays import chain
from verilays.worker import run_once


def book_for(client, room):
    with verilays.client(client):
        book_tool()(room=room, start_time="10:00")


def seal_all(db):
    run_once()
    run_once(now=actions(db)[-1]["deadline_at"])
    return actions(db)


def clients(db):
    return [row["client"] for row in actions(db)]


def test_each_client_gets_a_chain_of_its_own_numbered_from_1(bookings, tmp_path):
    book_for("clinic-a", room=1)
    book_for("clinic-b", room=2)
    book_for("clinic-a", room=3)
    book_tool()(room=4, start_time="10:00")
    a_first, b_only, _, untagged = seal_all(bookings)

    paths = [make_proof(tmp_path, row["action_id"]) for row in (a_first, b_only, untagged)]
    a, b, default = (json.loads(path.read_text()) for path in paths)

    assert [(c["client"], c["seq"]) for c in contents(a)] == [("clinic-a", 1), ("clinic-a", 2)]
    assert [(c["client"], c["seq"]) for c in contents(b)] == [("clinic-b", 1)]
    assert [(c["client"], c["seq"]) for c in contents(default)] == [(None, 1)]
    assert (a["client"], b["client"], default["client"]) == ("clinic-a", "clinic-b", None)
    assert [verify(path).exit_code for path in paths] == [0, 0, 0]
    assert "client   clinic-a" in verify(paths[0]).output


def test_a_proof_for_one_client_says_nothing_about_another(bookings, tmp_path):
    book_for("clinic-a", room=1)
    book_for("clinic-b", room=2)
    book_for("clinic-a", room=3)
    a_first, b_only, a_second = seal_all(bookings)

    text = make_proof(tmp_path, a_first["action_id"]).read_text()

    assert str(a_second["action_id"]) in text
    assert "clinic-b" not in text
    assert str(b_only["action_id"]) not in text


def test_another_clients_entry_mixed_into_a_proof_fails(bookings, tmp_path):
    book_for("clinic-a", room=1)
    book_for("clinic-b", room=2)
    a_row, b_row = seal_all(bookings)
    path = make_proof(tmp_path, a_row["action_id"])
    proof = json.loads(path.read_text())
    proof["entries"] += json.loads(make_proof(tmp_path, b_row["action_id"]).read_text())["entries"]
    path.write_text(json.dumps(proof))

    result = verify(path)

    assert result.exit_code == 1
    assert "belongs to another client" in result.output


def test_the_innermost_client_wins_and_the_outer_one_comes_back(bookings):
    tool = book_tool()
    with verilays.client("clinic-a"):
        with verilays.client("clinic-b"):
            tool(room=1, start_time="10:00")
        tool(room=2, start_time="10:00")
    tool(room=3, start_time="10:00")

    assert clients(bookings) == ["clinic-b", "clinic-a", None]


def test_requests_running_side_by_side_keep_their_own_client(db):
    @verilays.action(tool_name="send", system="test", verify=lambda p, r, c: None)
    async def send(to):
        await asyncio.sleep(0)  # the other request runs here
        return {}

    async def handle(client):
        with verilays.client(client):
            await asyncio.sleep(0)
            await send(to=client)

    async def both():
        await asyncio.gather(handle("clinic-a"), handle("clinic-b"))

    asyncio.run(both())

    assert [row["client"] == row["params"]["to"] for row in actions(db)] == [True, True]


def test_a_tool_that_raises_is_recorded_for_its_client(db):
    @verilays.action(tool_name="refund", system="test", verify=lambda p, r, c: None)
    def refund():
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError), verilays.client("clinic-a"):
        refund()

    assert clients(db) == ["clinic-a"]


@pytest.mark.parametrize("name", [None, "", 7, "clinic\0a", "x" * 201, "clinic\ud800"])
def test_a_name_that_cannot_be_used_records_no_client_and_the_tool_still_runs(bookings, caplog, name):
    with caplog.at_level(logging.WARNING), verilays.client("outer"), verilays.client(name):
        result = book_tool()(room=1, start_time="10:00")

    assert result["id"]
    assert clients(bookings) == [None]
    assert "no client" in caplog.text


def test_leaving_the_block_from_another_context_does_not_raise():
    # A streaming response can enter in one asyncio context and finish in another.
    block = verilays.client("clinic-a")
    contextvars.copy_context().run(block.__enter__)

    contextvars.copy_context().run(block.__exit__, None, None, None)


def test_a_store_from_before_clients_gets_the_column(bookings):
    bookings.execute("ALTER TABLE verilays_actions DROP COLUMN client")
    verilays.init(DSN)

    book_for("clinic-a", room=1)

    assert clients(bookings) == ["clinic-a"]


def test_a_call_for_a_client_is_never_recorded_without_it(bookings, caplog):
    # Recorded without its client, it would be sealed in the default chain next to other clients'.
    bookings.execute("ALTER TABLE verilays_actions DROP COLUMN client")

    with caplog.at_level(logging.WARNING), verilays.client("clinic-a"):
        result = book_tool()(room=1, start_time="10:00")

    assert result["id"]
    assert actions(bookings) == []
    assert "not checked" in caplog.text

    book_tool()(room=2, start_time="10:00")  # no client: nothing to lose, so recorded
    assert len(actions(bookings)) == 1


def test_a_missing_trust_column_does_not_cost_the_call_its_client(bookings):
    bookings.execute("ALTER TABLE verilays_actions DROP COLUMN trust")

    @verilays.action(tool_name="send", system="test", verify=lambda p, r, c: None, trust={"needs": 2})
    def send():
        return {}

    with verilays.client("clinic-a"):
        send()

    assert clients(bookings) == ["clinic-a"]


def test_another_clients_action_id_is_never_sealed_as_a_duplicate(bookings, tmp_path):
    book_for("clinic-a", room=1)
    book_for("clinic-b", room=1)
    book_for("clinic-b", room=1)
    run_once()
    a_row, b_first, b_again = actions(bookings)
    # What a worker from before clients writes: it matched duplicates across them.
    bookings.execute("UPDATE verilays_actions SET duplicate_of = %s WHERE action_id = %s",
                     (a_row["action_id"], b_first["action_id"]))
    bookings.execute("UPDATE verilays_actions SET duplicate_of = %s WHERE action_id = %s",
                     (b_first["action_id"], b_again["action_id"]))
    run_once(now=b_again["deadline_at"])

    first, again = contents(json.loads(make_proof(tmp_path, b_first["action_id"]).read_text()))

    assert first["duplicate_of"] is None
    assert again["duplicate_of"] == str(b_first["action_id"])


def test_a_default_chain_proof_warns_once_there_are_clients(bookings, tmp_path):
    book_tool()(room=1, start_time="10:00")
    [untagged] = seal_all(bookings)

    def proof(row):
        return cli("proof", str(row["action_id"]), "--out", str(tmp_path / "p.json")).output

    assert "default chain" not in proof(untagged)

    book_for("clinic-a", room=2)
    _, tagged = seal_all(bookings)

    assert "default chain" in proof(untagged)
    assert "default chain" not in proof(tagged)


def test_the_same_booking_for_two_clients_is_not_a_duplicate(bookings, monkeypatch):
    monkeypatch.setenv("VERILAYS_POSTGRES", DSN)

    @verilays.action.postgres("create_booking", table="bookings", lookup_field="id",
                              fields_to_compare=["room", "start_time"])
    def create_booking(room, start_time):
        with psycopg.connect(DSN) as conn:
            [new] = conn.execute("INSERT INTO bookings (room, start_time) VALUES (%s, %s) RETURNING id",
                                 (room, start_time)).fetchone()
        return {"id": new}

    for client in ("clinic-a", "clinic-b", "clinic-a"):
        with verilays.client(client):
            create_booking(room=4, start_time="10:00")
    run_once()

    first, other_client, again = actions(bookings)
    assert other_client["duplicate_of"] is None
    assert again["duplicate_of"] == first["action_id"]


def test_two_workers_sealing_at_once_leave_one_unbroken_chain(bookings, tmp_path, monkeypatch):
    book_for("clinic-a", room=1)
    book_for("clinic-a", room=2)
    run_once()
    first, second = actions(bookings)
    writing, go_on = threading.Event(), threading.Event()
    digest = chain.digest

    def slow_digest(content):
        if threading.current_thread().name == "first worker":
            writing.set()
            go_on.wait(10)  # its entry is not committed yet
        return digest(content)

    monkeypatch.setattr(chain, "digest", slow_digest)

    @contextmanager
    def worker(name, now):
        def run():
            with psycopg.connect(DSN, row_factory=dict_row) as conn:
                chain.seal(conn, now)

        thread = threading.Thread(target=run, name=name)
        thread.start()
        yield thread
        thread.join(10)

    # The first worker sees only the first verdict as final; the second one takes the other.
    with worker("first worker", first["deadline_at"]):
        assert writing.wait(10)
        with worker("second worker", second["deadline_at"]) as other:
            other.join(1)  # it has to wait for the first one
            go_on.set()

    path = make_proof(tmp_path, first["action_id"])
    assert [c["seq"] for c in contents(json.loads(path.read_text()))] == [1, 2]
    assert verify(path).exit_code == 0


def test_the_decorator_form_follows_an_async_function(db):
    @verilays.action("send", system="test", verify=lambda p, r, c: None)
    async def send():
        pass

    @verilays.client("clinic-a")
    async def handle():
        await asyncio.sleep(0)
        await send()

    @verilays.client("clinic-b")
    def handle_sync():
        asyncio.run(send())

    asyncio.run(handle())
    handle_sync()
    asyncio.run(send())

    assert clients(db) == ["clinic-a", "clinic-b", None]
    assert asyncio.iscoroutinefunction(handle)


def booking_for_customer(**settings):
    @verilays.action.postgres("book", table="bookings", lookup_field="id", client_from="customer", **settings)
    def book(id, customer):
        return {"id": id}

    return book


def test_client_from_names_the_client_where_no_block_reaches(bookings):
    book = booking_for_customer()

    thread = threading.Thread(target=book, args=(1, "clinic-a"))
    with verilays.client("clinic-a"):
        thread.start()
    thread.join()
    with verilays.client("clinic-b"):
        book(2, "clinic-b")

    assert clients(bookings) == ["clinic-a", "clinic-b"]
    assert [row["params"] for row in actions(bookings)] == [{"id": 1}, {"id": 2}]  # the name isn't saved twice


def test_an_argument_that_disagrees_with_the_block_gives_the_action_to_neither(bookings, caplog):
    with verilays.client("clinic-a"):
        booking_for_customer()(1, "clinic-b")

    assert clients(bookings) == [None]
    assert "recorded with no client" in caplog.text


def test_client_from_reads_a_langgraph_nodes_state(bookings):
    @verilays.langgraph.postgres("book", table="bookings", lookup_field="id", client_from="customer")
    def book(state):
        return {}

    book({"id": 1, "customer": "clinic-a"})

    assert clients(bookings) == ["clinic-a"]


def test_client_from_a_missing_argument_leaves_the_tool_unchecked(db, caplog):
    @verilays.action("send", system="test", verify=lambda p, r, c: None, client_from="custmer")
    def send(customer):
        return customer

    assert send("clinic-a") == "clinic-a"
    assert actions(db) == []
    assert "custmer" in caplog.text
