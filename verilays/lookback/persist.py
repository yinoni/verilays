"""Write look-back verdicts into the team's action store (when VERILAYS_DSN is set)."""
from datetime import datetime, timezone

from verilays.checks import CHECKER_VERSION
from verilays.store import find_lookback_action, link_lookback_duplicate, upsert_lookback_action

from .normalize import parse_time
from .types import FieldDiff, Verdict


def _action_created_at(action):
    time = parse_time(action.time)
    if time is None:
        return datetime.now(timezone.utc)
    if time.tzinfo is None:
        return time.replace(tzinfo=timezone.utc)
    return time


def _checked_fields(action, setup, verdict):
    """Only the fields the check compared, for params and result."""
    params = {}
    for column, argument in setup.fields_to_compare.items():
        if argument in action.arguments:
            params[argument] = action.arguments[argument]
    result = None
    if setup.lookup_field:
        [(column, name)] = setup.lookup_field.items()
        if action.result and name in action.result:
            result = {name: action.result[name]}
        elif name in action.arguments:
            params[name] = action.arguments[name]
    return params, result


def _evidence(verdict):
    evidence = {}
    if verdict.reason:
        evidence["reason"] = verdict.reason
    if verdict.key:
        evidence["key"] = verdict.key
    if verdict.diff:
        evidence["diff"] = {d.column: {"expected": d.expected, "got": d.got} for d in verdict.diff}
    if verdict.matched:
        evidence["matched"] = verdict.matched
    if verdict.notes:
        evidence["notes"] = verdict.notes
    if verdict.duplicate_of:
        evidence["duplicate_of_call"] = verdict.duplicate_of
    if verdict.found_by_fields:
        evidence["found_by_fields"] = True
    if verdict.record_key:
        # So a later run can still tell that a new call is a second create of this call's record.
        tool, identity = verdict.record_key
        evidence["record_key"] = [tool, [list(pair) for pair in identity]]
    return evidence


def _record_key(evidence):
    stored = evidence.get("record_key")
    if not (isinstance(stored, list) and len(stored) == 2 and isinstance(stored[1], list)):
        return None
    tool, identity = stored
    return (tool, tuple(tuple(pair) for pair in identity))


def should_check(existing, recheck):
    """Whether this look-back action should be checked again."""
    if existing is None or recheck:
        return True
    return existing["status"] == "unchecked"


def verdict_from_row(action, row):
    """Rebuild a report Verdict from a stored look-back row (no re-check, no rewrite)."""
    evidence = row.get("evidence") or {}
    if not isinstance(evidence, dict):
        evidence = {}
    diff = [
        FieldDiff(column=column, expected=pair.get("expected"), got=pair.get("got"))
        for column, pair in (evidence.get("diff") or {}).items()
        if isinstance(pair, dict)
    ]
    return Verdict(
        action,
        status=row["status"],
        reason=evidence.get("reason") or "",
        diff=diff,
        key=evidence.get("key") or {},
        found_by_fields=bool(evidence.get("found_by_fields")),
        matched=evidence.get("matched") or {},
        notes=list(evidence.get("notes") or []),
        duplicate_of=evidence.get("duplicate_of_call"),
        record_key=_record_key(evidence),
    )


def persist_verdicts(dsn, source, verdicts, setups, checked_at, recheck=False):
    """Write each verdict that was (re)checked. Skips final rows unless recheck. Returns counts."""
    written = skipped = 0
    duplicates = []
    for verdict in verdicts:
        # A call that couldn't be fetched isn't stored, so the next run tries it again.
        if verdict.no_setup or verdict.action.fetch_error:
            continue
        action = verdict.action
        existing = find_lookback_action(dsn, source, action.call_id)
        if not should_check(existing, recheck):
            skipped += 1
            continue
        setup = setups.get(action.tool)
        params, result = ({}, None) if setup is None else _checked_fields(action, setup, verdict)
        system = (setup.system if setup and setup.system else "records")
        if setup and setup.table:
            system = f"{system}:{setup.table}" if setup.system == "postgres" else system
        attempts = 1 if existing is None else int(existing["attempts"]) + 1
        upsert_lookback_action(
            dsn,
            source=source,
            action_type=action.tool,
            system=system,
            params=params,
            result=result,
            status=verdict.status,
            evidence=_evidence(verdict),
            run_id=action.trace_id or None,
            span_id=action.call_id,
            created_at=_action_created_at(action),
            checked_at=checked_at,
            checker_version=CHECKER_VERSION,
            attempts=attempts,
        )
        written += 1
        if verdict.duplicate_of is not None:
            duplicates.append(verdict)
    # After every row is written, so the first call's row exists even when it's later in the file.
    for verdict in duplicates:
        link_lookback_duplicate(dsn, source, verdict.action.call_id, verdict.duplicate_of)
    return {"written": written, "skipped": skipped}
