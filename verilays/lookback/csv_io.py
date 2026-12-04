"""The generic actions and records CSVs (and tables with the same columns).

Actions: one call per row. Reserved columns (guessed by name when unnamed): call_id, time, agent,
tool, result (the tool's answer as a JSON object), and optionally ended_at (when the call ended, e.g. a
phone call's end). Every other column is one of the tool's arguments.
Records: one record per row, a column per field.
"""
import csv
import io
import json

from .types import Action

ACTION_COLUMNS = ("call_id", "time", "agent", "tool", "result")

# Header aliases → canonical name when the setup doesn't override and no column has the exact name.
# Never names a booking argument is likely to have (start, start_time, id, name): a sheet with a
# start_time argument would lose it to the call's time.
_ALIASES = {
    "call_id": {"callid", "tool_call_id", "toolcallid", "span_id", "observation_id"},
    "time": {"timestamp", "created_at", "createdat", "called_at", "calledat"},
    "agent": {"agent_id", "agentid", "assistant", "assistant_id", "assistantid"},
    "tool": {"tool_name", "toolname", "action", "action_type"},
    "result": {"output", "answer", "return"},
    "ended_at": {"endedat", "call_ended_at", "end_timestamp"},
}


class FileError(ValueError):
    """A file can't be read as the format it should be; the message says what's wrong."""


def _norm(name):
    return "".join(ch for ch in name.lower() if ch.isalnum() or ch == "_").replace("__", "_")


def _guess_column(fieldnames, canonical, override):
    if override:
        if override not in fieldnames:
            raise FileError(f"the actions CSV has no {override!r} column")
        return override
    for name in fieldnames:
        if _norm(name) == canonical:
            return name
    aliases = _ALIASES[canonical]
    for name in fieldnames:
        if _norm(name) in aliases:
            return name
    return None


def _rows(text):
    return list(csv.DictReader(io.StringIO(text)))


def _cell(value):
    """A cell holding a JSON list or object (a list of guests, say) as that list or object; else as is."""
    if isinstance(value, str) and value[:1] in "[{":
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            pass
    return value


def read_actions(text, tool_column=None, call_id_column=None, time_column=None, agent_column=None,
                 result_column=None, ended_at_column=None):
    reader = csv.DictReader(io.StringIO(text))
    fieldnames = list(reader.fieldnames or [])
    if not fieldnames:
        raise FileError("the actions CSV has no header row")
    mapping = {
        "call_id": _guess_column(fieldnames, "call_id", call_id_column),
        "time": _guess_column(fieldnames, "time", time_column),
        "agent": _guess_column(fieldnames, "agent", agent_column),
        "tool": _guess_column(fieldnames, "tool", tool_column),
        "result": _guess_column(fieldnames, "result", result_column),
        "ended_at": _guess_column(fieldnames, "ended_at", ended_at_column),
    }
    missing = [name for name in ("call_id", "time", "agent", "tool") if mapping[name] is None]
    if missing:
        raise FileError(f"the actions CSV has no {', '.join(missing)} column")
    reserved = {column for column in mapping.values() if column}
    actions = []
    for row in reader:
        raw_result = (row.get(mapping["result"]) or "").strip() if mapping["result"] else ""
        result, readable = None, True
        if raw_result:
            try:
                result = json.loads(raw_result)
            except json.JSONDecodeError:
                result = None
            if not isinstance(result, dict):
                result, readable = None, False
        arguments = {name: _cell(value) for name, value in row.items() if name not in reserved}
        actions.append(Action(
            call_id=row[mapping["call_id"]],
            time=row[mapping["time"]],
            agent=row[mapping["agent"]],
            tool=row[mapping["tool"]],
            arguments=arguments,
            result=result,
            result_readable=readable,
            ended_at=(row.get(mapping["ended_at"]) or None) if mapping["ended_at"] else None,
        ))
    return actions


def read_records(text):
    return _rows(text)
