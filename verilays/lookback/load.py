"""Load actions or records from a path, picking the reader from the file's shape."""
import json
from pathlib import Path

from .csv_io import FileError, read_actions, read_records
from .ics import read_ics_records
from .langfuse import read_langfuse_actions
from .retell import read_retell_actions
from .vapi import read_vapi_actions


def _read_text(path):
    return Path(path).read_text(encoding="utf-8-sig")


def _looks_ics(text):
    head = text.lstrip()[:40].upper()
    return head.startswith("BEGIN:VCALENDAR") or "BEGIN:VEVENT" in text[:500].upper()


def _parse_json(text):
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise FileError(f"the file isn't valid JSON: {e}") from e


def _detect_actions_json(data):
    sample = data[0] if isinstance(data, list) and data else data
    if not isinstance(sample, dict):
        raise FileError("the JSON actions file must be an object or a list of objects")
    if "transcript_with_tool_calls" in sample:
        return read_retell_actions(data)
    if "messages" in sample and (
        "assistantId" in sample or "assistant_id" in sample or any(
            (m.get("role") in ("tool_calls", "tool_call_result") for m in sample.get("messages") or [])
        )
    ):
        return read_vapi_actions(data)
    if "input" in sample or sample.get("type") == "TOOL" or (
        isinstance(data, dict) and "data" in data
    ):
        return read_langfuse_actions(data)
    # Generic list of action-shaped objects.
    if {"call_id", "tool"} <= set(sample) or {"tool", "name"} <= set(sample):
        from .types import Action
        rows = data if isinstance(data, list) else [data]
        actions = []
        for row in rows:
            result = row.get("result") or row.get("output")
            readable = True
            if result is not None and not isinstance(result, dict):
                result, readable = None, False
            actions.append(Action(
                call_id=str(row.get("call_id") or row.get("id") or ""),
                time=str(row.get("time") or row.get("startTime") or ""),
                agent=str(row.get("agent") or row.get("agent_id") or ""),
                tool=str(row.get("tool") or row.get("name") or ""),
                arguments=dict(row.get("arguments") or row.get("input") or {}),
                result=result if isinstance(result, dict) else None,
                result_readable=readable,
                trace_id=str(row.get("trace_id") or row.get("traceId") or ""),
            ))
        return actions
    raise FileError("couldn't tell what kind of actions export this is "
                    "(expected Retell, Vapi, Langfuse, or a generic actions CSV/JSON)")


def load_actions(path, tool_column=None, call_id_column=None, time_column=None, agent_column=None):
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix in (".xlsx", ".xlsm"):
        from .excel_io import read_excel_actions
        return read_excel_actions(path)
    text = _read_text(path)
    if suffix == ".json" or text.lstrip()[:1] in "[{":
        return _detect_actions_json(_parse_json(text))
    # CSV / generic table — allow renaming the reserved columns from the setup later via kwargs.
    return read_actions(text, tool_column=tool_column, call_id_column=call_id_column,
                        time_column=time_column, agent_column=agent_column)


def load_records(path):
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix in (".xlsx", ".xlsm"):
        from .excel_io import read_excel_records
        return read_excel_records(path)
    text = _read_text(path)
    if suffix == ".ics" or _looks_ics(text):
        return read_ics_records(text)
    if suffix == ".json" or text.lstrip()[:1] in "[{":
        data = _parse_json(text)
        rows = data if isinstance(data, list) else [data]
        if not rows or not isinstance(rows[0], dict):
            raise FileError("the records JSON must be a list of objects")
        return [{str(k): ("" if v is None else v) for k, v in row.items()} for row in rows]
    return read_records(text)
