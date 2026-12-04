"""The YAML setup: how each tool's calls are checked, in the decorator's words.

    columns:                                   # optional: the actions table's own column names
      tool: function_name                      # call_id, time, agent, tool, result, ended_at
      time: called_at
    tools:
      create_booking:
        lookup_field: {id: booking_id}         # column: the answer's (or argument's) name; or just "id"
        fields_to_compare: [start_time, email] # or {column: argument}
        expected: {status: confirmed}          # values the tool sets that aren't its arguments
        find_by_fields: true                   # no id in the answer: find the record by the fields together
        last_changed: updated_at               # the column with when the record last changed
        status_column: status                  # the column that shows a record was cancelled...
        cancelled_value: cancelled             # ...and the value it has then
        one_record_per_call: true              # two calls on one record are a duplicate. Default: yes when
                                               # the id comes only from the answer, no when it's an argument
        system: postgres                       # optional, look the records up live instead of a file:
        table: bookings                        # postgres (table, db) or google_calendar; read-only,
        db: clinic                             # with the worker's variables (VERILAYS_POSTGRES_CLINIC)
"""
import yaml

from .csv_io import FileError
from .types import ToolSetup

KEYS = {"system", "table", "db", "lookup_field", "fields_to_compare", "expected", "find_by_fields",
        "last_changed", "status_column", "cancelled_value", "one_record_per_call"}


COLUMN_KEYS = {"call_id", "time", "agent", "tool", "result", "ended_at"}


def read_columns(text):
    """The setup's `columns:` mapping, {call_id/time/agent/tool/result: the actions table's column}."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise FileError(f"the setup isn't valid YAML: {e}")
    columns = (data or {}).get("columns") if isinstance(data, dict) else None
    if columns is None:
        return {}
    if not isinstance(columns, dict):
        raise FileError("the setup's `columns:` must be a mapping, e.g. tool: function_name")
    unknown = set(columns) - COLUMN_KEYS
    if unknown:
        raise FileError(f"columns: unknown keys {', '.join(sorted(map(str, unknown)))}"
                        f" (use {', '.join(sorted(COLUMN_KEYS))})")
    return {str(name): str(column) for name, column in columns.items()}


def by_column(names):
    """"id" or ["room"] → {"id": "id"} or {"room": "room"}; a dict {column: name} is already in this shape."""
    if isinstance(names, dict):
        return {str(column): str(name) for column, name in names.items()}
    if isinstance(names, str):
        return {names: names}
    return {str(name): str(name) for name in names}


def read_setup(text):
    """{tool name: ToolSetup}. A setup that can't be used raises FileError saying why."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise FileError(f"the setup isn't valid YAML: {e}")
    if not isinstance(data, dict) or not isinstance(data.get("tools"), dict):
        raise FileError("the setup needs a `tools:` mapping, tool name → its check")
    tools = {}
    for name, config in data["tools"].items():
        if not isinstance(config, dict):
            raise FileError(f"tool {name}: its check must be a mapping")
        unknown = set(config) - KEYS
        if unknown:
            raise FileError(f"tool {name}: unknown keys {', '.join(sorted(unknown))}")
        lookup = config.get("lookup_field")
        if lookup is not None:
            lookup = by_column(lookup)
            if len(lookup) != 1:
                raise FileError(f"tool {name}: lookup_field must name one field")
        compare = by_column(config.get("fields_to_compare") or [])
        if lookup is None and not compare:
            raise FileError(f"tool {name}: needs a lookup_field or fields_to_compare")
        if config.get("one_record_per_call") not in (None, True, False):
            raise FileError(f"tool {name}: one_record_per_call must be true or false")
        if (config.get("status_column") is None) != (config.get("cancelled_value") is None):
            raise FileError(f"tool {name}: set status_column and cancelled_value together")
        tools[str(name)] = ToolSetup(lookup_field=lookup, fields_to_compare=compare,
                                     expected=dict(config.get("expected") or {}),
                                     find_by_fields=bool(config.get("find_by_fields", False)),
                                     last_changed=config.get("last_changed"),
                                     status_column=config.get("status_column"),
                                     cancelled_value=config.get("cancelled_value"),
                                     system=config.get("system"),
                                     table=config.get("table"),
                                     db=config.get("db"),
                                     one_record_per_call=config.get("one_record_per_call"))
    return tools
