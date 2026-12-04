"""The look-back check: each past action against the records as they are now. Pure: no I/O."""
from datetime import datetime, timedelta, timezone

from .normalize import is_after, normalize, parse_time, same
from .types import FieldDiff, Verdict

# How long after a call (its end, when known) the agent's own write can still be landing.
WRITE_SETTLES = timedelta(minutes=2)


def _answer_value(action, name):
    """The value under name in the tool's answer first, then its arguments; None when neither has it."""
    if action.result is not None and name in action.result:
        return action.result[name]
    return action.arguments.get(name)


def _expected_values(action, setup):
    """{column: the value the record should have}: the tool's argument, or the setup's expected value."""
    values = {column: action.arguments.get(argument) for column, argument in setup.fields_to_compare.items()}
    values.update(setup.expected)
    return values


def check_action(action, setup, records):
    if action.fetch_error:
        return fetch_failed(action)
    if not action.result_readable:
        return Verdict(action, "unchecked", "the result wasn't readable")
    value = None
    if setup.lookup_field is not None:
        [(column, name)] = setup.lookup_field.items()
        value = _answer_value(action, name)
    if normalize(value) is None:
        if setup.lookup_field is None or setup.find_by_fields:
            return _check_by_fields(action, setup, records)
        return Verdict(action, "unchecked", f"no id in the answer ({name})")

    key = {column: value}
    found = [i for i, record in enumerate(records) if same(value, record.get(column))[0]]
    if not found:
        return _missing(action, setup, key)
    if len(found) > 1:
        return Verdict(action, "unchecked", f"more than one record matched {column}={value}", key=key)
    [index] = found
    verdict = _compare(action, setup, records[index], key, index)
    id_from_answer_only = normalize(action.arguments.get(name)) is None
    verdict.record_key = _record_key(action, setup, key, default=id_from_answer_only)
    return verdict


def _identity(key):
    """The record's identity from the lookup that found it: normalised, so 7 and "7" are one record,
    and one instant written in two timezones is one time.
    """
    def text(value):
        value = normalize(value)
        if isinstance(value, datetime) and value.tzinfo is not None:
            value = value.astimezone(timezone.utc)
        return str(value)
    return tuple(sorted((column, text(value)) for column, value in key.items()))


def _same_status(a, b):
    """Status values compare without case: a calendar writes CANCELLED, a setup may say cancelled."""
    return a is not None and b is not None and str(a).strip().casefold() == str(b).strip().casefold()


def _record_key(action, setup, key, default):
    makes_own_record = default if setup.one_record_per_call is None else setup.one_record_per_call
    return (action.tool, _identity(key)) if makes_own_record else None


def _check_by_fields(action, setup, records):
    """No id: the record is the one whose compared fields all have the call's values."""
    key = {column: action.arguments.get(argument) for column, argument in setup.fields_to_compare.items()}
    found = [i for i, record in enumerate(records)
             if all(same(value, record.get(column))[0] for column, value in key.items())]
    if not found:
        return _missing(action, setup, key, found_by_fields=True)
    if len(found) > 1:
        match = ", ".join(f"{column}={value}" for column, value in key.items())
        return Verdict(action, "mismatch", "possible double booking", key=key, found_by_fields=True,
                       notes=[f"{len(found)} records match {match}"])
    [index] = found
    verdict = _compare(action, setup, records[index], key, index)
    verdict.found_by_fields = True
    verdict.record_key = _record_key(action, setup, key, default=True)
    return verdict


def _missing(action, setup, key, found_by_fields=False):
    # Records with a status column keep cancelled ones, so a record that isn't there was never written.
    # Without one, it may have been written and deleted since.
    reason = "not found" if setup.status_column else "not found now: may have been deleted since"
    return Verdict(action, "missing", reason, key=key, found_by_fields=found_by_fields)


def _compare(action, setup, record, key, index):
    diff, matched, notes = [], {}, []
    for column, expected in _expected_values(action, setup).items():
        got = record.get(column)
        equal, note = same(expected, got)
        if not equal and column == setup.status_column and _same_status(expected, got):
            equal, note = True, None
        if note:
            notes.append(f"{column} {note}")
        if equal:
            matched[column] = got
        else:
            diff.append(FieldDiff(column, expected, got))

    last_changed = record.get(setup.last_changed) if setup.last_changed else None
    # None when the records don't say when they changed, or the value isn't a date-time.
    # The agent's own write lands after the call's time (a phone call's time is when it started), so a
    # field only "changed later" when the record changed after the call ended plus a settling margin;
    # a change inside that window is the agent's write. A create never writes a cancelled status, so
    # any cancel after the call started is someone's later change.
    write_settled = action.ended_at or action.time
    changed_after_call = (is_after(last_changed, write_settled, margin=WRITE_SETTLES)
                          if last_changed else None)
    cancelled_after_call = is_after(last_changed, action.time) if last_changed else None
    changed_note = f"(last changed {last_changed})" if last_changed else ""
    # A cancel tool that set the status to cancelled did its job: only an unexpected cancel counts.
    expected_status = _expected_values(action, setup).get(setup.status_column) if setup.status_column else None
    cancelled = (setup.status_column is not None
                 and _same_status(record.get(setup.status_column), setup.cancelled_value)
                 and not _same_status(expected_status, setup.cancelled_value))

    # Cancelled after the call: someone else's change. With no usable time we can't tell when, so it
    # isn't counted against the agent either. Only a cancel proven before the call is a mismatch
    # (shown even if status wasn't in fields_to_compare).
    if cancelled and cancelled_after_call is True:
        return Verdict(action, "ambiguous", "cancelled later", key=key, notes=[changed_note, *notes],
                       record_index=index)
    if cancelled and cancelled_after_call is None:
        return Verdict(action, "ambiguous", "cancelled (we can't tell when)", key=key, notes=notes,
                       record_index=index)
    if cancelled and not any(d.column == setup.status_column for d in diff):
        diff.append(FieldDiff(setup.status_column, expected_status, record.get(setup.status_column)))
    if diff and changed_after_call is True:
        return Verdict(action, "ambiguous", "changed later", diff=diff, key=key, notes=[changed_note, *notes],
                       record_index=index)
    if diff:
        return Verdict(action, "mismatch", diff=diff, key=key, notes=notes, record_index=index)
    return Verdict(action, "verified", key=key, matched=matched, notes=notes, record_index=index)


def time_order(action):
    """Sort key for calls by time: instants in UTC, times without a timezone as written, unreadable last."""
    time = parse_time(action.time)
    if time is None:
        return (1, datetime.min)
    if time.tzinfo is not None:
        time = time.astimezone(timezone.utc).replace(tzinfo=None)
    return (0, time)


def mark_duplicates(verdicts):
    """A later call of a tool that makes one record per call, resolving to a record an earlier call of
    the same tool already resolved to, is its duplicate. Keyed on the record's identity, not its
    position, so it works the same for a records file and for live lookups.
    """
    first = {}
    for verdict in sorted(verdicts, key=lambda v: time_order(v.action)):
        if verdict.record_key is None:
            continue
        if verdict.record_key in first:
            verdict.duplicate_of = first[verdict.record_key].action.call_id
        else:
            first[verdict.record_key] = verdict


def fetch_failed(action):
    return Verdict(action, "unchecked", f"couldn't fetch the call: {action.fetch_error}")


def run_lookback(actions, records, setups):
    """One Verdict per action, in the actions' order."""
    verdicts = []
    for action in actions:
        setup = setups.get(action.tool)
        if action.fetch_error:
            verdicts.append(fetch_failed(action))
        elif setup is None:
            verdicts.append(Verdict(action, "unchecked", f"the setup has no check for {action.tool}",
                                    no_setup=True))
        else:
            verdicts.append(check_action(action, setup, records))
    mark_duplicates(verdicts)
    return verdicts
