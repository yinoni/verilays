"""The generic actions and records CSVs.

Actions: one call per row, with the columns call_id, time, agent and tool, and result (the tool's answer as
a JSON object, empty when there was none), and optionally ended_at (when the call ended, e.g. a phone
call's end). Every other column is one of the tool's arguments.
Records: one record per row, a column per field.
"""
import csv
import io
import json

from .types import Action

ACTION_COLUMNS = ("call_id", "time", "agent", "tool", "result")
OPTIONAL_COLUMNS = ("ended_at",)


class FileError(ValueError):
    """A file can't be read as the format it should be; the message says what's wrong."""


def _rows(text):
    return list(csv.DictReader(io.StringIO(text)))


def read_actions(text):
    reader = csv.DictReader(io.StringIO(text))
    missing = [column for column in ACTION_COLUMNS if column not in (reader.fieldnames or [])]
    if missing:
        raise FileError(f"the actions CSV has no {', '.join(missing)} column")
    actions = []
    for row in reader:
        raw_result = (row.get("result") or "").strip()
        result, readable = None, True
        if raw_result:
            try:
                result = json.loads(raw_result)
            except json.JSONDecodeError:
                result = None
            if not isinstance(result, dict):
                result, readable = None, False
        arguments = {name: value for name, value in row.items()
                     if name not in ACTION_COLUMNS and name not in OPTIONAL_COLUMNS}
        actions.append(Action(call_id=row["call_id"], time=row["time"], agent=row["agent"], tool=row["tool"],
                              arguments=arguments, result=result, result_readable=readable,
                              ended_at=row.get("ended_at") or None))
    return actions


def read_records(text):
    return _rows(text)
