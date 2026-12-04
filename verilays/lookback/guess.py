"""Guess a setup from actions + records: which answer field is the id, which arguments match columns."""
from collections import Counter, defaultdict
from datetime import datetime, timezone

from .normalize import normalize, same

# A lookup must hit exactly one records column for at least this share of sampled actions.
LOOKUP_BAR = 0.5
# A compared field must equal that record's column for at least this share of matched actions.
COMPARE_BAR = 0.5
SAMPLE = 50


def summarize_tools(actions):
    """[{tool, count, example_fields}] for the tools found in the actions, most common first."""
    by_tool = defaultdict(list)
    for action in actions:
        by_tool[action.tool].append(action)
    summary = []
    for tool, group in sorted(by_tool.items(), key=lambda item: (-len(item[1]), item[0])):
        example = group[0]
        fields = sorted({*example.arguments, *(example.result or {})})
        summary.append({"tool": tool, "count": len(group), "example_fields": fields})
    return summary


def _answer_fields(action):
    names = []
    if isinstance(action.result, dict):
        names.extend(("result", k) for k in action.result)
    names.extend(("argument", k) for k in action.arguments)
    return names


def _value(action, source, name):
    if source == "result":
        return (action.result or {}).get(name)
    return action.arguments.get(name)


def _index_keys(value):
    """The keys a value is filed under in a column index: one per item for a list (an event's attendees).
    Instants are filed in UTC, so one instant written in two timezones is one key.
    """
    items = value if isinstance(value, (list, tuple)) else [value]
    keys = []
    for item in items:
        item = normalize(item)
        if item is None:
            continue
        if isinstance(item, datetime) and item.tzinfo is not None:
            item = item.astimezone(timezone.utc)
        keys.append((type(item).__name__, str(item)))
    return keys


def _column_index(records):
    """{column: {key: [record indexes]}}, built once, so each lookup is a dict hit and not a scan."""
    index = defaultdict(lambda: defaultdict(list))
    for i, record in enumerate(records):
        for column, cell in record.items():
            for key in _index_keys(cell):
                index[column][key].append(i)
    return index


def _guess_lookup(actions, records, index=None):
    """(lookup_field dict or None, matched_count, sampled_count, matched action→record index)."""
    sample = actions[:SAMPLE]
    if not sample or not records:
        return None, 0, 0, {}
    index = index if index is not None else _column_index(records)

    # For each (source, name), which records column holds its values uniquely most often?
    best = None
    for source, name in _answer_fields(sample[0]):
        column_hits = Counter()
        matched = {}
        for action in sample:
            keys = _index_keys(_value(action, source, name))
            if len(keys) != 1:
                continue
            [key] = keys
            # Prefer values that appear in exactly one record of exactly one column.
            unique_cols = [(column, hits[0]) for column, by_key in index.items()
                           if len(hits := by_key.get(key, ())) == 1]
            if len(unique_cols) == 1:
                column, record_index = unique_cols[0]
                column_hits[column] += 1
                matched[id(action)] = record_index
        if not column_hits:
            continue
        column, hits = column_hits.most_common(1)[0]
        score = hits / len(sample)
        if score >= LOOKUP_BAR and (best is None or hits > best[1]):
            best = ({column: name}, hits, len(sample), matched, source)
    if best is None:
        return None, 0, len(sample), {}
    lookup, hits, n, matched, _source = best
    return lookup, hits, n, matched


def _guess_compare(actions, records, matched):
    """Argument names whose values equal the matched record's columns for most matched actions."""
    if not matched:
        return {}
    sample = [a for a in actions[:SAMPLE] if id(a) in matched]
    columns = list(records[0]) if records else []
    compare = {}
    for argument in {name for action in sample for name in action.arguments}:
        best_col, best_hits = None, 0
        for column in columns:
            hits = 0
            for action in sample:
                expected = action.arguments.get(argument)
                got = records[matched[id(action)]].get(column)
                if same(expected, got)[0]:
                    hits += 1
            if hits > best_hits:
                best_col, best_hits = column, hits
        if best_col and best_hits / len(sample) >= COMPARE_BAR:
            # Don't reuse the lookup column as a compared field when names collide on id-like cols.
            compare[best_col] = argument
    return compare


def _guess_meta(records):
    """last_changed / status_column / cancelled_value from column names and values."""
    if not records:
        return {}
    columns = list(records[0])
    meta = {}
    for column in columns:
        lower = column.lower().replace(" ", "_")
        if lower in ("last_changed", "last_modified", "updated_at", "updated", "modified"):
            meta["last_changed"] = column
        if lower in ("status", "event_status", "state"):
            # A status column is only usable with the value that means cancelled: the setup needs both.
            values = {str(r.get(column, "")).lower() for r in records}
            for cancelled in ("cancelled", "canceled", "deleted"):
                if cancelled in values:
                    meta["status_column"] = column
                    meta["cancelled_value"] = next(
                        str(r.get(column)) for r in records
                        if str(r.get(column, "")).lower() == cancelled
                    )
                    break
    return meta


def draft_setup(actions, records):
    """A proposed setup plus match counts, or a plain message when nothing clears the bar."""
    by_tool = defaultdict(list)
    for action in actions:
        by_tool[action.tool].append(action)

    tools = {}
    match_counts = {}
    index = _column_index(records)
    for tool, group in by_tool.items():
        lookup, hits, n, matched = _guess_lookup(group, records, index)
        if lookup is None:
            continue
        compare = _guess_compare(group, records, matched)
        lookup_col = next(iter(lookup))
        compare.pop(lookup_col, None)
        config = {"lookup_field": lookup, "fields_to_compare": compare or {}}
        config.update(_guess_meta(records))
        tools[tool] = config
        match_counts[tool] = {"matched": hits, "sampled": n}

    if not tools:
        return {
            "tools": {},
            "match_counts": {},
            "message": ("we couldn't find your agent's ids in this file; "
                        "is it the right calendar or table?"),
        }
    return {"tools": tools, "match_counts": match_counts, "message": ""}


def render_draft(actions, records):
    """Plain text: tools found, then a draft YAML setup with match counts."""
    import yaml

    lines = ["Tools found"]
    for row in summarize_tools(actions):
        fields = ", ".join(row["example_fields"]) or "(no fields)"
        noun = "call" if row["count"] == 1 else "calls"
        lines.append(f"  {row['tool']}: {row['count']} {noun}; example fields: {fields}")
    lines.append("")
    draft = draft_setup(actions, records)
    if not draft["tools"]:
        lines.append(draft["message"])
        return "\n".join(lines)
    lines.append("Draft setup")
    for tool, counts in draft["match_counts"].items():
        lines.append(f"  # {tool}: matched {counts['matched']} of {counts['sampled']}")
    payload = {"tools": draft["tools"]}
    lines.append(yaml.safe_dump(payload, sort_keys=False).rstrip())
    lines.append("")
    lines.append("Pass --setup with a file like this to run the check.")
    return "\n".join(lines)
