"""Load actions or records from a path, picking the reader from the file's shape."""
import hashlib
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


def _platform(data):
    """"retell", "vapi" or "langfuse" from the export's shape; None for a generic list of actions."""
    sample = data[0] if isinstance(data, list) and data else data
    if not isinstance(sample, dict):
        raise FileError("the JSON actions file must be an object or a list of objects")
    if "transcript_with_tool_calls" in sample:
        return "retell"
    if "messages" in sample and (
        "assistantId" in sample or "assistant_id" in sample or any(
            (m.get("role") in ("tool_calls", "tool_call_result") for m in sample.get("messages") or [])
        )
    ):
        return "vapi"
    if "input" in sample or sample.get("type") == "TOOL" or (
        isinstance(data, dict) and "data" in data
    ):
        return "langfuse"
    return None


_PLATFORM_READERS = {"retell": read_retell_actions, "vapi": read_vapi_actions, "langfuse": read_langfuse_actions}


def _is_lean(data):
    return isinstance(data, dict) and "verilays_actions" in data


def _detect_actions_json(data):
    if _is_lean(data):
        # Written by `verilays pull`; imported here so the pure core never loads the HTTP code.
        from .pull import read_lean_file
        return read_lean_file(data)
    platform = _platform(data)
    if platform is not None:
        return _PLATFORM_READERS[platform](data)
    sample = data[0] if isinstance(data, list) and data else data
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


def load_actions(path, columns=None):
    """columns: the setup's {call_id, time, agent, tool, result: column name} for tables (CSV, Excel)."""
    path = Path(path)
    suffix = path.suffix.lower()
    overrides = {f"{name}_column": column for name, column in (columns or {}).items()}
    if suffix in (".xlsx", ".xlsm"):
        from .excel_io import read_excel_actions
        return read_excel_actions(path, **overrides)
    text = _read_text(path)
    if suffix == ".json" or text.lstrip()[:1] in "[{":
        return _detect_actions_json(_parse_json(text))
    return read_actions(text, **overrides)


def default_source(path):
    """Where a run's calls come from, so a rerun recognises them: the platform for a Retell, Vapi or
    Langfuse export (their call ids are unique), else "file-" and a fingerprint of the file, so two
    teams' files that both number their calls 1, 2, 3 never share results.
    """
    path = Path(path)
    if path.suffix.lower() not in (".xlsx", ".xlsm"):
        text = _read_text(path)
        if path.suffix.lower() == ".json" or text.lstrip()[:1] in "[{":
            data = _parse_json(text)
            # A file `verilays pull` wrote: its calls are the platform's, stored under its name.
            platform = data.get("source") if _is_lean(data) else _platform(data)
            if platform is not None:
                return platform
    return "file-" + hashlib.sha256(path.read_bytes()).hexdigest()[:12]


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
