"""`verilays backfill --from` and `verilays pull`: Retell, Vapi and Langfuse faked at the HTTP boundary.

The fake (examples/lookback/fake_platforms.py) serves the clinic kit's week of calls in each platform's
own shape, so a pull must give the same verdicts as the kit's calls.json read from the file.
"""
import importlib.util
import json
import time
import uuid
from pathlib import Path

import pytest
from click.testing import CliRunner

from verilays import lookback, platforms
from tests.conftest import db  # noqa: F401 (fixture)
from verilays.cli import main

KIT = Path(__file__).parents[2] / "examples" / "lookback"
WINDOW = ["--since", "2026-12-01", "--until", "2026-12-10"]
CHECK = ["--records", str(KIT / "calendar.ics"), "--setup", str(KIT / "setup.yaml")]

_spec = importlib.util.spec_from_file_location("fake_platforms", KIT / "fake_platforms.py")
fake_platforms = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fake_platforms)


@pytest.fixture
def fake(monkeypatch):
    """Start the fake; returns a function that (re)starts it with options and gives its request log."""
    servers = []

    def start(**options):
        server, served, base = fake_platforms.start(**options)
        servers.append(server)
        for name, value in fake_platforms.env(base).items():
            monkeypatch.setenv(name, value)
        return served

    monkeypatch.delenv("VERILAYS_DSN", raising=False)
    yield start
    for server in servers:
        server.shutdown()


def run(*args):
    result = CliRunner().invoke(main, list(args))
    return result


def backfill(platform, *extra):
    result = run("backfill", "--from", platform, *WINDOW, *CHECK, "--rate", "1000", "--no-langfuse-scores", *extra)
    assert result.exit_code == 0, result.output
    return result.output


def statuses(report):
    """{tool call id: what the report says about it}, from the report's lines that start with an id."""
    found = {}
    for line in report.splitlines():
        words = line.split("  ")
        if words[0].startswith(("tc_", "call_")) and len(words) > 1:
            found[words[0]] = words[1].split()[0] if words[1][:3] != "id=" else "verified"
    return found


def file_verdicts():
    actions = lookback.load_actions(KIT / "calls.json")
    records = lookback.load_records(KIT / "calendar.ics")
    setups = lookback.read_setup((KIT / "setup.yaml").read_text())
    return {v.action.call_id: (v.status, v.duplicate_of) for v in lookback.run_lookback(actions, records, setups)}


@pytest.mark.parametrize("platform", ["retell", "vapi", "langfuse"])
def test_pulling_gives_the_same_verdicts_as_the_exported_file(fake, platform):
    fake()

    report = backfill(platform)

    assert "3 of 7 checked calls need attention (43%)." in report
    expected = file_verdicts()
    assert expected["tc_03a"][0] == "mismatch" and "tc_03a  mismatch" in report
    assert expected["tc_04a"][0] == "missing" and "tc_04a  missing" in report
    assert expected["tc_06b"][1] == "tc_06a" and "tc_06b  duplicate  same record as tc_06a" in report
    assert expected["tc_01b"][0] == "ambiguous" and "tc_01b  changed later" in report
    assert expected["tc_05a"][0] == "ambiguous" and "tc_05a  cancelled later" in report
    assert "Not checked (no setup for these tools): check_availability ×3" in report
    assert f"Pulled from {platform.capitalize()}, 2026-12-01T00:00:00Z to 2026-12-10T00:00:00Z" in report


def test_the_sample_is_cut_from_the_list_before_any_call_is_fetched(fake):
    served = fake()

    report = backfill("retell", "--sample", "3")

    fetched = [path for method, path, _ in served.requests if "get-call" in path]
    assert sorted(p.rsplit("/", 1)[1] for p in fetched) == ["call_06", "call_07", "call_08"]
    assert "checked the latest 3 of 8 calls" in report


def test_sample_all_follows_every_page_of_the_list(fake):
    served = fake(page_size=3)

    report = backfill("retell", "--sample", "all")

    lists = [body for method, path, body in served.requests if path.endswith("list-calls")]
    assert len(lists) == 3
    assert "checked all 8 calls" in report


def test_langfuse_samples_per_tool_and_follows_the_cursor(fake):
    served = fake(page_size=2)

    report = backfill("langfuse", "--tool", "create_booking", "--sample", "3")

    lists = [query for method, path, query in served.requests if path.endswith("observations")]
    assert all(query["name"] == "create_booking" for query in lists)
    assert len(lists) == 2  # stopped once it had 3, though the cursor said there was more
    checked = [call_id for call_id in statuses(report)]
    # The latest three bookings: Eden's, and Ariel's two.
    assert set(checked) >= {"tc_08a", "tc_06a", "tc_06b"} and "tc_03a" not in checked
    assert "check_availability" not in report


def test_the_window_and_agent_go_to_the_platform(fake):
    served = fake()

    result = run("backfill", "--from", "retell", "--since", "2026-12-08T00:00:00Z", "--until", "2026-12-10",
                 "--agent", "agent_sunrise_reception", *CHECK, "--rate", "1000")

    [body] = [body for method, path, body in served.requests if path.endswith("list-calls")]
    assert body["filter_criteria"]["agent"] == [{"agent_id": "agent_sunrise_reception"}]
    assert body["filter_criteria"]["start_timestamp"]["value"] == [1796688000000, 1796860800000]
    # Calls 1-3 were on 7 December: only calls 4-8 are in the window.
    assert "checked all 5 calls" in result.output
    assert "tc_01b" not in result.output and "tc_04a  missing" in result.output


def test_a_call_that_cant_be_fetched_is_unchecked_with_the_reason_and_the_run_carries_on(fake):
    fake(fail=["call_03"])

    report = backfill("vapi")

    assert "call_03  couldn't fetch the call: HTTP 500" in report
    assert "tc_03a" not in report
    assert "tc_04a  missing" in report
    assert "1 couldn't be fetched" in report


def test_a_refused_key_stops_with_what_to_check(fake, monkeypatch):
    fake()
    monkeypatch.setenv("RETELL_API_KEY", "bad")

    result = run("backfill", "--from", "retell", *WINDOW, *CHECK)

    assert result.exit_code != 0
    assert "Retell refused the key" in result.output


def test_a_missing_key_names_the_variable_to_set(fake, monkeypatch):
    fake()
    monkeypatch.delenv("VAPI_API_KEY")

    result = run("backfill", "--from", "vapi", *WINDOW, *CHECK)

    assert result.exit_code != 0
    assert "VAPI_API_KEY is not set" in result.output


@pytest.mark.parametrize("args, message", [
    (["--actions", str(KIT / "calls.json"), "--from", "retell"], "one of them"),
    ([], "one of them"),
    (["--from", "retell", "--sample", "0"], "at least 1"),
    (["--from", "retell", "--since", "last week"], "duration like 7d"),
    (["--from", "retell", "--since", "7x"], "duration like 7d"),
    (["--from", "retell", "--since", "2026-12-10", "--until", "2026-12-01"], "window is empty"),
])
def test_wrong_pull_options_are_refused_with_a_reason(fake, args, message):
    fake()

    result = run("backfill", *args, *CHECK)

    assert result.exit_code != 0
    assert message in result.output


def test_requests_are_spaced_by_the_rate(fake):
    fake()

    started = time.monotonic()
    result = run("backfill", "--from", "retell", *WINDOW, *CHECK, "--sample", "3", "--rate", "10")

    assert result.exit_code == 0, result.output
    # One list and three calls fetched: four requests at 10 a second take at least 0.3 s.
    assert time.monotonic() - started >= 0.3


def test_pull_writes_only_the_checked_tools_and_compared_fields_and_backfill_reads_it_back(fake, tmp_path):
    fake()
    out = tmp_path / "actions.json"

    result = run("pull", "--from", "retell", *WINDOW, "--setup", str(KIT / "setup.yaml"), "--out", str(out),
                 "--rate", "1000")

    assert result.exit_code == 0, result.output
    written = json.loads(out.read_text())
    rows = written["actions"]
    assert {row["tool"] for row in rows} == {"create_booking", "reschedule_booking"}
    assert len(rows) == 9
    # Only what the setup compares: the patient's name never leaves.
    assert set(rows[0]["arguments"]) == {"start_time", "email"}
    assert "Dana Levi" not in out.read_text()

    checked = run("backfill", "--actions", str(out), *CHECK)
    assert checked.exit_code == 0, checked.output
    assert "3 of 7 checked calls need attention (43%)." in checked.output
    assert "tc_06b  duplicate  same record as tc_06a" in checked.output
    assert "tc_01b  changed later" in checked.output


def retell_call(call_id, start_ms, *tool_calls, agent="agent_a"):
    """A Retell call: tool_calls are (tool call id, name, arguments dict, result dict)."""
    transcript = []
    for tid, name, arguments, answer in tool_calls:
        transcript.append({"role": "tool_call_invocation", "tool_call_id": tid, "name": name,
                           "arguments": json.dumps(arguments)})
        transcript.append({"role": "tool_call_result", "tool_call_id": tid, "content": json.dumps(answer)})
    return {"call_id": call_id, "agent_id": agent, "start_timestamp": start_ms,
            "transcript_with_tool_calls": transcript}


DEC_8 = 1796688000000  # 2026-12-08T00:00:00Z


def test_the_lean_file_keeps_types_odd_argument_names_and_an_update_that_echoes_its_id(fake, tmp_path):
    """Two updates of one record aren't a duplicate; a true stays a boolean; an argument named "time"
    stays an argument and the call keeps its own time.
    """
    def update(tid, start):
        return (tid, "move_visit", {"visit_id": "v1", "time": "10:00", "confirmed": True, "note": "x"},
                {"visit_id": "v1", "status": "moved"})

    fake(calls=[retell_call("call_1", DEC_8 + 3_600_000, update("tc_1", 0)),
                retell_call("call_2", DEC_8 + 7_200_000, update("tc_2", 0))])
    setup = tmp_path / "setup.yaml"
    setup.write_text("tools:\n  move_visit:\n    lookup_field: {id: visit_id}\n"
                     "    fields_to_compare: {slot: time, confirmed: confirmed}\n")
    records = tmp_path / "records.json"
    records.write_text(json.dumps([{"id": "v1", "slot": "10:00", "confirmed": True}]))
    out = tmp_path / "actions.json"

    direct = run("backfill", "--from", "retell", *WINDOW, "--records", str(records), "--setup", str(setup),
                 "--rate", "1000")
    pulled = run("pull", "--from", "retell", *WINDOW, "--setup", str(setup), "--out", str(out), "--rate", "1000")
    from_file = run("backfill", "--actions", str(out), "--records", str(records), "--setup", str(setup))

    assert pulled.exit_code == 0, pulled.output
    assert "All 2 checked calls passed." in direct.output
    assert "All 2 checked calls passed." in from_file.output
    assert "from 2026-12-08T01:00:00Z to 2026-12-08T02:00:00Z" in from_file.output
    assert json.loads(out.read_text())["actions"][0]["arguments"] == {"visit_id": "v1", "time": "10:00",
                                                                      "confirmed": True}


def test_vapi_pages_back_through_the_window_and_counts_every_call(fake, monkeypatch):
    from verilays.lookback import pull

    monkeypatch.setattr(pull, "VAPI_PAGE", 3)
    served = fake(page_size=3)

    report = backfill("vapi", "--sample", "all")

    lists = [query for method, path, query in served.requests if path == "/vapi/call"]
    assert len(lists) > 2  # paged, 3 at a time
    fetched = [path for method, path, _ in served.requests if path.startswith("/vapi/call/")]
    assert len(fetched) == len(set(fetched)) == 8
    assert "checked all 8 calls" in report
    assert "3 of 7 checked calls need attention (43%)." in report


def test_vapi_paging_keeps_calls_created_at_the_same_instant_across_a_page_boundary(fake, monkeypatch):
    from verilays.lookback import pull

    monkeypatch.setattr(pull, "VAPI_PAGE", 3)
    booking = ("tc_{}", "create_booking", {"start_time": "2026-12-09T10:00:00Z"}, {"event_id": "e{}"})
    calls = [retell_call(f"c{n}", DEC_8 + ms, tuple(part.format(n) if isinstance(part, str) else part
                                                     for part in booking))
             for n, ms in enumerate([5000, 4000, 3000, 3000, 1000])]
    served = fake(calls=calls, page_size=3)

    result = run("backfill", "--from", "vapi", *WINDOW, "--sample", "all", "--rate", "1000", *CHECK)

    fetched = sorted(path.rsplit("/", 1)[1] for method, path, _ in served.requests
                     if path.startswith("/vapi/call/"))
    assert fetched == ["c0", "c1", "c2", "c3", "c4"]
    assert "checked all 5 calls" in result.output


def test_when_a_list_stops_early_the_report_never_says_all(fake, monkeypatch):
    from verilays.lookback import pull

    monkeypatch.setattr(pull, "VAPI_PAGE", 3)
    monkeypatch.setattr(pull, "LANGFUSE_MAX_SCAN", 4)
    fake(page_size=3)

    vapi = backfill("vapi", "--sample", "3")
    langfuse = backfill("langfuse", "--sample", "all")

    assert "checked the latest 3 calls (the window may hold more)" in vapi
    assert "checked the latest 6 tool calls (the window may hold more)" in langfuse


def test_a_call_that_answers_with_no_body_is_unchecked_and_the_run_carries_on(fake):
    fake(empty=["call_04"])

    report = backfill("retell")

    assert "call_04  couldn't fetch the call: the answer wasn't a call" in report
    assert "tc_03a  mismatch" in report


class FakeLangfuseClient:
    def __init__(self, fail=False):
        self.scores, self.fail = [], fail

    def create_score(self, **score):
        if self.fail:
            raise RuntimeError("Langfuse is down")
        self.scores.append(score)

    def flush(self):
        pass


def test_langfuse_verdicts_go_back_as_the_verilays_score_and_unchecked_never_does(fake, monkeypatch):
    fake(fail=[])
    client = FakeLangfuseClient()
    monkeypatch.setattr(platforms._Langfuse, "__init__", lambda self: setattr(self, "client", client))

    result = run("backfill", "--from", "langfuse", *WINDOW, *CHECK, "--rate", "1000")

    assert result.exit_code == 0, result.output
    by_observation = {score["observation_id"]: score for score in client.scores}
    assert set(by_observation) == {"tc_01b", "tc_02c", "tc_03a", "tc_04a", "tc_05a", "tc_06a", "tc_06b",
                                   "tc_07a", "tc_08a"}
    assert by_observation["tc_03a"]["value"] == "mismatch"
    assert by_observation["tc_03a"]["trace_id"] == "call_03"
    assert by_observation["tc_01b"]["value"] == "ambiguous"
    assert "Langfuse: sent 9 verdicts" in result.output
    # The report's last line no longer says it only read.
    assert "and sent 9 verdicts to Langfuse as the verilays score. It never called" in result.output

    # A rerun sends the same score ids, so Langfuse replaces the scores instead of adding more.
    first_ids = {score["score_id"] for score in client.scores}
    client.scores.clear()
    run("backfill", "--from", "langfuse", *WINDOW, *CHECK, "--rate", "1000")
    assert {score["score_id"] for score in client.scores} == first_ids
    assert all(uuid.UUID(score_id) for score_id in first_ids)


def test_a_langfuse_score_failure_warns_and_the_report_still_prints(fake, monkeypatch):
    fake()
    client = FakeLangfuseClient(fail=True)
    monkeypatch.setattr(platforms._Langfuse, "__init__", lambda self: setattr(self, "client", client))

    result = run("backfill", "--from", "langfuse", *WINDOW, *CHECK, "--rate", "1000")

    assert result.exit_code == 0, result.output
    assert "Couldn't send the verdicts to Langfuse: Langfuse is down" in result.output
    assert "3 of 7 checked calls need attention (43%)." in result.output


def test_no_langfuse_scores_sends_nothing(fake, monkeypatch):
    fake()
    client = FakeLangfuseClient()
    monkeypatch.setattr(platforms._Langfuse, "__init__", lambda self: setattr(self, "client", client))

    backfill("langfuse")

    assert client.scores == []


def test_since_takes_minutes_hours_days_and_weeks_back_from_now():
    from datetime import datetime, timedelta, timezone

    from verilays.lookback.pull import parse_moment

    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    assert parse_moment("7d", now) == now - timedelta(days=7)
    assert parse_moment("12h", now) == now - timedelta(hours=12)
    assert parse_moment("2w", now) == now - timedelta(weeks=2)
    assert parse_moment("30m", now) == now - timedelta(minutes=30)
    assert parse_moment("2026-12-01", now) == datetime(2026, 12, 1, tzinfo=timezone.utc)


def test_a_stored_run_skips_pulled_calls_next_time_but_retries_one_that_couldnt_be_fetched(fake, db, monkeypatch):
    from tests.conftest import DSN  # noqa: F811

    fake(fail=["call_03"])
    monkeypatch.setenv("VERILAYS_DSN", DSN)

    first = run("backfill", "--from", "retell", *WINDOW, *CHECK, "--rate", "1000")
    assert first.exit_code == 0, first.output
    assert "Store (retell): wrote 8, skipped 0." in first.output

    fake()  # call_03 answers now
    second = run("backfill", "--from", "retell", *WINDOW, *CHECK, "--rate", "1000")
    assert second.exit_code == 0, second.output
    assert "Store (retell): wrote 1, skipped 8." in second.output
    assert "tc_03a  mismatch" in second.output
