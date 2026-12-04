"""The try-it page (web/try): its Python side, and the same engine run in the browser's Python.

The engine test runs every planted case through Pyodide under Node, exactly as the page does, and needs
the same report as the command line. It's skipped unless Node and Pyodide are installed:
    npm install --prefix web
"""
import datetime
import html
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from click.testing import CliRunner

from verilays.cli import main
from verilays.lookback import page

ROOT = Path(__file__).parents[2]
CASES = Path(__file__).parent / "cases"
KIT = ROOT / "examples" / "lookback"
CHECKED_AT = "2026-12-04T12:00:00+00:00"


def kit_tools():
    return yaml.safe_load((KIT / "setup.yaml").read_text())["tools"]


def test_the_proposal_lists_every_tool_and_guesses_a_match_for_the_bookings():
    proposal = page.propose(str(KIT / "calls.json"), str(KIT / "calendar.ics"))

    assert proposal["ok"] and proposal["message"] == ""
    by_tool = {tool["tool"]: tool for tool in proposal["tools"]}
    assert by_tool["create_booking"]["setup"]["lookup_field"] == {"id": "event_id"}
    assert by_tool["create_booking"]["matched"] == [7, 8]
    # A read-only tool is listed, unticked, so the person can still choose to check it.
    assert by_tool["check_availability"]["setup"] is None and by_tool["check_availability"]["count"] == 3
    # The record can be found by the answer's event_id; only what the agent sent can be compared.
    assert {"start_time", "email", "event_id"} <= set(by_tool["create_booking"]["fields"])
    assert by_tool["create_booking"]["arguments"] == ["start_time", "email", "patient_name"]
    assert "attendee_emails" in proposal["columns"]


def test_records_that_match_nothing_say_so_in_plain_words(tmp_path):
    records = tmp_path / "rooms.csv"
    records.write_text("room,price\n1,10\n")

    proposal = page.propose(str(KIT / "calls.json"), str(records))

    assert proposal["ok"]
    assert proposal["message"] == "we couldn't find your agent's ids in this file; is it the right calendar or table?"
    assert all(tool["setup"] is None for tool in proposal["tools"])


@pytest.mark.parametrize("name, content, error", [
    ("calls.json", "{not json", "isn't valid JSON"),
    ("calls.csv", "call_id,time,agent,tool\n", "no tool calls"),
])
def test_a_calls_file_that_cant_be_used_is_an_error_in_words_not_a_crash(tmp_path, name, content, error):
    calls = tmp_path / name
    calls.write_text(content)

    proposal = page.propose(str(calls), str(KIT / "calendar.ics"))

    assert proposal["ok"] is False and error in proposal["error"]


def test_checking_with_no_tool_ticked_asks_for_one():
    result = page.check(str(KIT / "calls.json"), str(KIT / "calendar.ics"), {})

    assert result == {"ok": False, "error": "choose at least one tool to check"}


def test_a_match_the_setup_rejects_is_an_error_in_words():
    tools = {"create_booking": {"lookup_field": {"id": "event_id"}, "fields_to_compare": {},
                                "status_column": "status"}}

    result = page.check(str(KIT / "calls.json"), str(KIT / "calendar.ics"), tools)

    assert result["ok"] is False and "cancelled_value" in result["error"]


def test_the_page_report_is_the_command_line_report_and_its_html_holds_every_line():
    when = datetime.datetime.fromisoformat(CHECKED_AT)
    cli = CliRunner().invoke(main, ["backfill", "--actions", str(KIT / "calls.json"), "--records",
                                    str(KIT / "calendar.ics"), "--setup", str(KIT / "setup.yaml")]).output

    result = page.check(str(KIT / "calls.json"), str(KIT / "calendar.ics"), kit_tools(), when)

    # The command line says when it ran; everything else is the same.
    assert result["text"].splitlines()[1:] == cli.rstrip("\n").splitlines()[1:]
    assert "tc_04a" in result["html"] and "3 of 7 checked calls need attention (43%)." in result["html"]
    for line in result["text"].splitlines():
        if line and not line.startswith(("agent ", "agent_")):  # the table is a table in the HTML
            for part in line.split("  "):
                assert html.escape(part.strip()) in result["html"], part
    assert yaml.safe_load(result["setup"]) == {"tools": kit_tools()}


def test_values_from_the_files_are_escaped_in_the_html(tmp_path):
    calls = tmp_path / "calls.csv"
    calls.write_text('call_id,time,agent,tool,result,start_time\n<b>c1</b>,2026-12-01T10:00:00Z,<script>x</script>,'
                     'book,"{""id"": ""1""}",10:00\n')
    records = tmp_path / "records.csv"
    records.write_text("id,start_time\n1,11:00\n")

    result = page.check(str(calls), str(records), {"book": {"lookup_field": {"id": "id"},
                                                             "fields_to_compare": {"start_time": "start_time"}}})

    assert "<script>" not in result["html"] and "&lt;script&gt;" in result["html"]
    assert "&lt;b&gt;c1&lt;/b&gt;" in result["html"]


# ---- The form's rules (web/try/form.mjs), under Node ----

def _node():
    node = shutil.which("node")
    if node is None:
        pytest.skip("the page's JavaScript tests need Node")
    return node


def form(*states, tmp_path):
    (tmp_path / "states.json").write_text(json.dumps([list(states)]))
    run = subprocess.run([_node(), str(ROOT / "web" / "form_test.mjs"), str(tmp_path / "states.json")],
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)[0]


def state(tool="book", on=True, lookup=("id", "booking_id"), compare=(("start", "start_time"),), expected=(),
          last_changed="", status="", cancelled=""):
    return {"tool": tool, "on": on, "lookup": list(lookup), "compare": [list(row) for row in compare],
            "expected": [list(row) for row in expected], "lastChanged": last_changed, "status": status,
            "cancelled": cancelled}


def test_the_form_gives_the_setup_the_command_line_reads(tmp_path):
    result = form(state(compare=[("start", "start_time"), ("", "")], expected=[("status", "confirmed")],
                        last_changed="updated", status="status", cancelled=" cancelled "),
                  state(tool="check_slots", on=False), tmp_path=tmp_path)

    assert result == {"tools": {"book": {"fields_to_compare": {"start": "start_time"},
                                         "lookup_field": {"id": "booking_id"}, "expected": {"status": "confirmed"},
                                         "last_changed": "updated", "status_column": "status",
                                         "cancelled_value": "cancelled"}}}


def test_without_a_lookup_the_form_finds_the_record_by_the_compared_fields(tmp_path):
    result = form(state(lookup=("", "")), tmp_path=tmp_path)

    assert result == {"tools": {"book": {"fields_to_compare": {"start": "start_time"}, "find_by_fields": True}}}


def test_a_record_field_named_like_a_javascript_built_in_is_an_ordinary_field(tmp_path):
    result = form(state(lookup=("__proto__", "booking_id"), compare=[("constructor", "start_time")]), tmp_path=tmp_path)

    assert result == {"tools": {"book": {"fields_to_compare": {"constructor": "start_time"},
                                         "lookup_field": {"__proto__": "booking_id"}}}}


@pytest.mark.parametrize("bad, error", [
    (state(compare=[("start", "")]), "choose both sides of each field to compare"),
    (state(compare=[("start", "a"), ("start", "b")]), "start is compared twice"),
    (state(expected=[("start", "10:00")]), "start is checked twice"),
    (state(lookup=("id", "")), "choose both sides of how its record is found"),
    (state(lookup=("", ""), compare=[]), "choose how its record is found, or a field to compare"),
    (state(status="status"), "say which status value means cancelled"),
    (state(on=False), "Tick at least one tool to check"),
])
def test_an_incomplete_form_says_what_to_fix_before_anything_runs(tmp_path, bad, error):
    assert error in form(bad, tmp_path=tmp_path)["error"]


# ---- The engine test: the same, in the browser's Python ----

def _lean_kit(tmp_path):
    """The clinic kit as the lean file `verilays pull` writes."""
    from datetime import timezone

    from verilays import lookback
    from verilays.lookback.pull import Pulled, lean_file

    actions = lookback.load_actions(KIT / "calls.json")
    window = datetime.datetime(2026, 12, 1, tzinfo=timezone.utc), datetime.datetime(2026, 12, 10, tzinfo=timezone.utc)
    text, _ = lean_file(Pulled("retell", actions, *window, 8, 8, "calls", 50),
                        lookback.read_setup((KIT / "setup.yaml").read_text()))
    (tmp_path / "lean.json").write_text(text)
    return str(tmp_path / "lean.json")


def _engine_cases(tmp_path):
    kit = {"actions": str(KIT / "calls.json"), "records": str(KIT / "calendar.ics"), "checked_at": CHECKED_AT}
    cases = [{"name": "clinic kit", **kit, "tools": kit_tools()},
             {"name": "clinic kit, match as proposed", **kit, "tools": "as proposed"},
             {"name": "clinic kit, lean file", **kit, "actions": _lean_kit(tmp_path), "tools": kit_tools()}]
    for folder in sorted(CASES.iterdir()):
        setup = folder / "setup.yaml"
        if not setup.exists():
            continue
        data = yaml.safe_load(setup.read_text())
        if "columns" in data:  # the page has no columns: step; the CSV must use the usual names
            continue
        cases.append({"name": folder.name, "actions": str(folder / "actions.csv"),
                      "records": str(folder / "records.csv"), "tools": data["tools"], "checked_at": CHECKED_AT})
    return cases


def test_the_browser_engine_gives_the_command_line_report_on_every_planted_case(tmp_path):
    node = shutil.which("node")
    if node is None or not (ROOT / "web" / "node_modules" / "pyodide").exists():
        pytest.skip("the browser engine test needs Node and Pyodide: npm install --prefix web")
    sys.path.insert(0, str(ROOT / "web"))
    try:
        from build import build
    finally:
        sys.path.pop(0)
    dist = build(tmp_path / "dist")
    cases = _engine_cases(tmp_path)
    (tmp_path / "cases.json").write_text(json.dumps(cases))

    run = subprocess.run([node, str(ROOT / "web" / "engine_test.mjs"), str(dist), str(tmp_path / "cases.json")],
                         capture_output=True, text=True, timeout=600)
    assert run.returncode == 0, run.stderr[-2000:]
    browser = json.loads(run.stdout)

    when = datetime.datetime.fromisoformat(CHECKED_AT)
    assert len(browser) == len(cases) > 20
    # Confirming the guess unchanged sends exactly the guessed match, and gives the command line's report.
    as_proposed = browser["clinic kit, match as proposed"]
    guessed = page.propose(str(KIT / "calls.json"), str(KIT / "calendar.ics"))
    assert as_proposed["tools"] == {t["tool"]: t["setup"] for t in guessed["tools"] if t["setup"]}
    (tmp_path / "guessed.yaml").write_text(page.setup_yaml(as_proposed["tools"]))
    cli = CliRunner().invoke(main, ["backfill", "--actions", str(KIT / "calls.json"), "--records",
                                    str(KIT / "calendar.ics"), "--setup", str(tmp_path / "guessed.yaml")]).output
    assert as_proposed["report"]["text"].splitlines()[1:] == cli.rstrip("\n").splitlines()[1:]

    for case in cases:
        tools = browser[case["name"]]["tools"]
        expected = page.check(case["actions"], case["records"], tools, when)
        got = browser[case["name"]]["report"]
        assert got["ok"], (case["name"], got)
        assert got["text"] == expected["text"], case["name"]
        assert got["html"] == expected["html"], case["name"]
        # JavaScript has no None: a value that's None in Python arrives missing.
        assert browser[case["name"]]["proposal"] == _without_none(page.propose(case["actions"], case["records"]))


def _without_none(value):
    if isinstance(value, dict):
        return {key: _without_none(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [_without_none(item) for item in value]
    return value
