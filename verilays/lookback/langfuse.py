"""Langfuse tool observations export → actions."""
from .types import Action


def _as_dict(value):
    """A dict as is; a JSON object in a string (the API sends input and output as text) parsed."""
    if isinstance(value, str) and value.lstrip().startswith("{"):
        import json
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return {}
    return value if isinstance(value, dict) else {}


def _agent(row):
    """The agent's name: the trace's name or user when the export has them, else one group, "langfuse".
    Never the trace id: that would give every conversation its own row in the per-agent table.
    """
    metadata = _as_dict(row.get("metadata"))
    for value in (row.get("traceName"), row.get("trace_name"), metadata.get("agent"),
                  row.get("userId"), row.get("user_id")):
        if value:
            return str(value)
    return "langfuse"


def read_langfuse_actions(data):
    """data: one observation or a list. Input → arguments, output → result, id → call_id, traceId → trace."""
    rows = data if isinstance(data, list) else [data]
    if isinstance(data, dict) and "data" in data and isinstance(data["data"], list):
        rows = data["data"]
    actions = []
    for row in rows:
        row_type = str(row.get("type") or "").upper()
        if row_type and row_type != "TOOL":
            continue
        output = row.get("output")
        readable = True
        result = None
        if output is None or output == "":
            result = None
        elif isinstance(output, dict):
            result = output
        elif isinstance(output, str):
            import json
            try:
                parsed = json.loads(output)
                result = parsed if isinstance(parsed, dict) else None
                readable = isinstance(parsed, dict) or parsed is None
            except json.JSONDecodeError:
                result, readable = None, False
        else:
            result, readable = None, False
        actions.append(Action(
            call_id=str(row.get("id") or ""),
            time=str(row.get("startTime") or row.get("start_time") or ""),
            ended_at=row.get("endTime") or row.get("end_time") or None,
            agent=_agent(row),
            tool=str(row.get("name") or ""),
            arguments=_as_dict(row.get("input")),
            result=result,
            result_readable=readable,
            trace_id=str(row.get("traceId") or row.get("trace_id") or ""),
        ))
    return actions
