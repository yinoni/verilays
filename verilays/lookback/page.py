"""What the try-it page asks of the look-back core, in plain data the page's JavaScript can read.

The page runs this in the browser (Pyodide): the files are written to the browser's in-memory disk and
never leave it. Two steps, as on the command line: propose a match from the two files, then check with
the match the person confirmed.
"""
import datetime

import yaml

from .compare import run_lookback
from .csv_io import FileError
from .guess import draft_setup, summarize_tools
from .load import load_actions, load_records
from .report_text import render, render_html
from .setup_yaml import read_setup


def _load(actions_path, records_path):
    actions = load_actions(actions_path)
    if not actions:
        raise FileError("the calls file has no tool calls in it")
    records = load_records(records_path)
    if not records:
        raise FileError("the records file has no records in it")
    return actions, records


def _record_columns(records):
    columns = []
    for record in records:
        columns += [column for column in record if column not in columns]
    return columns


def propose(actions_path, records_path):
    """The tools found and the match Verilays guesses, for the page's form.

    {"ok": True, "tools": [{"tool", "count", "arguments": [argument names], "fields": [argument and answer
    names], "setup": the guessed
    setup or None, "matched": [k, n] or None}], "columns": [the records' columns], "message": "" or why
    nothing matched}; {"ok": False, "error": "..."} when a file can't be read.
    """
    try:
        actions, records = _load(actions_path, records_path)
    except FileError as e:
        return {"ok": False, "error": str(e)}
    draft = draft_setup(actions, records)
    tools = []
    for row in summarize_tools(actions):
        arguments, answers = [], []
        for action in actions:
            if action.tool == row["tool"]:
                arguments += [str(name) for name in action.arguments if str(name) not in arguments]
                answers += [str(name) for name in action.result or {} if str(name) not in answers]
        counts = draft["match_counts"].get(row["tool"])
        # A record is found by an answer or an argument; compared fields are what the agent sent, the arguments.
        tools.append({"tool": row["tool"], "count": row["count"], "arguments": arguments,
                      "fields": arguments + [name for name in answers if name not in arguments],
                      "setup": draft["tools"].get(row["tool"]),
                      "matched": [counts["matched"], counts["sampled"]] if counts else None})
    return {"ok": True, "tools": tools, "columns": _record_columns(records), "message": draft["message"]}


def setup_yaml(tools):
    """The confirmed match as the YAML a person would pass with --setup on the command line."""
    return yaml.safe_dump({"tools": tools}, sort_keys=False)


def check(actions_path, records_path, tools, checked_at=None):
    """The report for the confirmed match. tools: {tool: setup}, as the form built it.

    {"ok": True, "text", "html", "setup": the same match as YAML}; {"ok": False, "error"} when the match
    or a file isn't usable.
    """
    if not tools:
        return {"ok": False, "error": "choose at least one tool to check"}
    text = setup_yaml(tools)
    try:
        setups = read_setup(text)
        actions, records = _load(actions_path, records_path)
    except FileError as e:
        return {"ok": False, "error": str(e)}
    checked_at = checked_at or datetime.datetime.now(datetime.timezone.utc)
    verdicts = run_lookback(actions, records, setups)
    return {"ok": True, "text": render(verdicts, checked_at), "html": render_html(verdicts, checked_at),
            "setup": text}
