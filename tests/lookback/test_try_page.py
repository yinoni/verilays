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
    assert {"start_time", "email", "event_id"} <= set(by_tool["create_booking"]["fields"])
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


# ---- The engine test: the same, in the browser's Python ----

def _engine_cases():
    cases = [{"name": "clinic kit", "actions": str(KIT / "calls.json"), "records": str(KIT / "calendar.ics"),
              "tools": kit_tools(), "checked_at": CHECKED_AT}]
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
    cases = _engine_cases()
    (tmp_path / "cases.json").write_text(json.dumps(cases))

    run = subprocess.run([node, str(ROOT / "web" / "engine_test.mjs"), str(dist), str(tmp_path / "cases.json")],
                         capture_output=True, text=True, timeout=600)
    assert run.returncode == 0, run.stderr[-2000:]
    browser = json.loads(run.stdout)

    when = datetime.datetime.fromisoformat(CHECKED_AT)
    assert len(browser) == len(cases) > 20
    for case in cases:
        expected = page.check(case["actions"], case["records"], case["tools"], when)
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
