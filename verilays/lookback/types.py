from dataclasses import dataclass, field


@dataclass(frozen=True)
class Action:
    """One past tool call: what the agent did and what the tool answered."""
    call_id: str
    time: str
    agent: str
    tool: str
    arguments: dict
    # The tool's answer as a dict; None when the call has no answer.
    result: dict | None = None
    # False when the answer was there but couldn't be read as a JSON object.
    result_readable: bool = True
    # The platform's call or trace id (Retell call_id, Vapi call id, Langfuse trace id).
    trace_id: str = ""
    # When the call ended, if the export says (a phone call's end): the agent's own write lands before it.
    ended_at: str | None = None
    # Why the call couldn't be fetched from the platform; such an action is unchecked with this reason.
    fetch_error: str | None = None


@dataclass(frozen=True)
class ToolSetup:
    """How one tool's calls are checked, in the decorator's words."""
    # {column: answer or argument name}; None finds the record by fields_to_compare together.
    lookup_field: dict | None
    # {column: argument name}
    fields_to_compare: dict
    # {column: value} for values the tool sets that aren't its arguments.
    expected: dict = field(default_factory=dict)
    # Without an id in the answer, find the record by fields_to_compare together.
    find_by_fields: bool = False
    # The column with the time the record was last changed.
    last_changed: str | None = None
    # The column with the record's status, and the status a cancelled record has.
    status_column: str | None = None
    cancelled_value: str | None = None
    # Live check: "postgres", "google_calendar", or a records file (None / "records").
    system: str | None = None
    table: str | None = None
    # system postgres: which database, as the worker names it (VERILAYS_POSTGRES_<DB>); None is the default.
    db: str | None = None
    # Whether each call of this tool makes its own record, so two calls on one record are a duplicate.
    # None decides from the call: yes when the record's id comes only from the tool's answer (a create),
    # or the record is found by fields; no when the id is one of the arguments (an update or a cancel).
    one_record_per_call: bool | None = None


@dataclass(frozen=True)
class FieldDiff:
    column: str
    expected: object
    got: object


@dataclass
class Verdict:
    action: Action
    # verified, mismatch, missing, ambiguous or unchecked
    status: str
    # What a person reads next to the status: "not found", "changed later", "no id in the answer", ...
    reason: str = ""
    diff: list = field(default_factory=list)
    # The lookup that found the record, {column: value}.
    key: dict = field(default_factory=dict)
    # True when the record was found by the compared fields together, not by an id.
    found_by_fields: bool = False
    # The compared values of a verified record, {column: value}.
    matched: dict = field(default_factory=dict)
    # Notes on how values were compared, e.g. that a time was read as wall clock time.
    notes: list = field(default_factory=list)
    # The call id of an earlier action that resolved to the same record.
    duplicate_of: str | None = None
    # Index of the record in the records table, when exactly one was found.
    record_index: int | None = None
    # (tool, the record's identity) when this call makes its own record; two calls with one key are duplicates.
    record_key: tuple | None = None
    # True when the setup has no check for this tool: listed once, left out of the counts.
    no_setup: bool = False
