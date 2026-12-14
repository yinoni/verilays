"""`verilays lookback` reading the records live from Postgres (the test database on localhost:55432)."""
import psycopg
import pytest
from click.testing import CliRunner
from psycopg.rows import dict_row

from tests.conftest import DSN
from verilays.cli import main
from verilays.lookback import Action, load_actions, read_setup, run_lookback
from verilays.lookback.live import _connect, read_live

ACTIONS = """call_id,time,agent,tool,result,start_time,email
call-1,2026-11-02T10:00:00Z,receptionist,create_booking,"{""booking_id"": 1}",2026-11-03T10:00:00Z,dana@example.com
call-2,2026-11-02T10:00:00Z,receptionist,create_booking,"{""booking_id"": 2}",2026-11-03T12:00:00Z,omer@example.com
call-3,2026-11-02T10:00:00Z,receptionist,create_booking,"{""booking_id"": 3}",2026-11-03T14:00:00Z,lior@example.com
"""

SETUP = """tools:
  create_booking:
    system: postgres
    table: lookback_bookings
    lookup_field: {id: booking_id}
    fields_to_compare: [start_time, email]
    last_changed: updated_at
"""


@pytest.fixture
def table(monkeypatch):
    """lookback_bookings: booking 1 as booked, 2 moved after the call, 3 never written."""
    monkeypatch.setenv("VERILAYS_POSTGRES", DSN)
    with psycopg.connect(DSN, autocommit=True, row_factory=dict_row) as conn:
        conn.execute("DROP TABLE IF EXISTS lookback_bookings")
        conn.execute("CREATE TABLE lookback_bookings (id int PRIMARY KEY, start_time timestamptz, email text,"
                     " updated_at timestamptz)")
        conn.execute("INSERT INTO lookback_bookings VALUES"
                     " (1, '2026-11-03T10:00:00Z', 'dana@example.com', '2026-11-02T10:00:30Z'),"
                     " (2, '2026-11-03T13:00:00Z', 'omer@example.com', '2026-11-05T08:00:00Z')")
        yield conn
        conn.execute("DROP TABLE lookback_bookings")


def lookback(tmp_path, setup=SETUP):
    (tmp_path / "actions.csv").write_text(ACTIONS)
    (tmp_path / "setup.yaml").write_text(setup)
    return CliRunner().invoke(main, ["lookback", "--actions", str(tmp_path / "actions.csv"),
                                     "--setup", str(tmp_path / "setup.yaml")])


def statuses(actions, setups, records, skipped):
    verdicts = run_lookback(actions, [], setups, records, skipped)
    return {v.action.call_id: (v.status, v.reason) for v in verdicts}


def booking_calls(count):
    return [Action(call_id=f"call-{n}", time="2026-11-02T10:00:00Z", agent="receptionist", tool="create_booking",
                   arguments={"start_time": "2026-11-03T10:00:00Z", "email": "dana@example.com"},
                   result={"booking_id": n})
            for n in range(1, count + 1)]


class CountingLimiter:
    def __init__(self):
        self.queries = 0

    def wait(self):
        self.queries += 1


def test_a_moved_and_a_missing_booking_read_live_from_postgres(table, tmp_path):
    (tmp_path / "actions.csv").write_text(ACTIONS)
    actions = load_actions(str(tmp_path / "actions.csv"))
    setups = read_setup(SETUP)

    records, skipped = read_live(actions, setups, CountingLimiter())

    assert statuses(actions, setups, records, skipped) == {
        "call-1": ("verified", ""),
        "call-2": ("ambiguous", "changed later"),
        "call-3": ("missing", "not found now: may have been deleted since"),
    }


def test_a_thousand_calls_of_one_tool_send_one_query(table):
    table.execute("INSERT INTO lookback_bookings SELECT n, '2026-11-03T10:00:00Z', 'dana@example.com', NULL"
                  " FROM generate_series(3, 1000) n")
    limiter = CountingLimiter()

    records, skipped = read_live(booking_calls(1000), read_setup(SETUP), limiter)

    assert limiter.queries == 1
    assert len(records["create_booking"]) == 1000
    assert skipped == {}


def test_a_call_found_both_by_id_and_by_fields_reads_its_row_once(table):
    setups = read_setup(SETUP.replace("last_changed: updated_at", "find_by_fields: true"))
    by_id, by_fields = booking_calls(1)[0], booking_calls(1)[0]
    by_fields = Action(**{**by_fields.__dict__, "call_id": "call-9", "result": {}})

    records, skipped = read_live([by_id, by_fields], setups, CountingLimiter())

    assert [row["id"] for row in records["create_booking"]] == [1]


def test_the_connection_refuses_writes(table):
    connections = {}
    conn = _connect(None, connections)

    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        conn.execute("DELETE FROM lookback_bookings")
    conn.close()


def test_a_tool_with_a_wrong_setting_is_skipped_and_the_others_are_still_checked(table, monkeypatch):
    monkeypatch.delenv("VERILAYS_POSTGRES_CRM", raising=False)
    setups = read_setup(SETUP + """  cancel_booking:
    system: postgres
    table: no_such_table
    lookup_field: id
    fields_to_compare: []
    expected: {status: cancelled}
  update_contact:
    system: postgres
    db: crm
    table: contacts
    lookup_field: id
""")
    actions = [*booking_calls(1),
               Action(call_id="call-c", time="2026-11-02T10:00:00Z", agent="receptionist", tool="cancel_booking",
                      arguments={"id": 1}),
               Action(call_id="call-u", time="2026-11-02T10:00:00Z", agent="receptionist", tool="update_contact",
                      arguments={"id": 7})]

    records, skipped = read_live(actions, setups, CountingLimiter())

    assert set(skipped) == {"cancel_booking", "update_contact"}
    assert "VERILAYS_POSTGRES_CRM" in skipped["update_contact"]
    assert statuses(actions, setups, records, skipped)["call-1"] == ("verified", "")
    assert statuses(actions, setups, records, skipped)["call-c"][0] == "unchecked"


def test_a_skipped_tool_warns_once_on_stderr(table, tmp_path):
    result = lookback(tmp_path, SETUP.replace("lookback_bookings", "no_such_table"))

    assert result.exit_code == 0, result.output
    assert result.stderr.count("warning: create_booking not checked") == 1


def test_a_tool_checked_from_a_file_still_needs_records(table, tmp_path):
    result = lookback(tmp_path, SETUP.replace("    system: postgres\n", ""))

    assert result.exit_code == 2


def test_the_database_url_can_come_from_an_env_file(table, tmp_path, monkeypatch):
    monkeypatch.delenv("VERILAYS_POSTGRES")
    (tmp_path / "live.env").write_text(f"VERILAYS_POSTGRES={DSN}\n")
    (tmp_path / "actions.csv").write_text(ACTIONS)
    (tmp_path / "setup.yaml").write_text(SETUP)

    result = CliRunner().invoke(main, ["lookback", "--env-file", str(tmp_path / "live.env"),
                                       "--actions", str(tmp_path / "actions.csv"),
                                       "--setup", str(tmp_path / "setup.yaml")])

    assert result.exit_code == 0, result.output
    assert "not checked" not in result.stderr
