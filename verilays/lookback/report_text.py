"""The look-back report, as plain text and as HTML: one list of blocks, two ways to print it."""
import html
import math
from collections import Counter

from .compare import time_order
from .normalize import parse_time

STATUSES = ("verified", "mismatch", "missing", "ambiguous", "unchecked")
VERIFIED_EXAMPLES = 3


def _show(value):
    """A value as printed: text trimmed, so a stray space in the data doesn't end the line."""
    if isinstance(value, (list, tuple)):
        return ", ".join(str(_show(item)) for item in value)
    return value.strip() if isinstance(value, str) else value


def _values(values):
    return "  ".join(f"{column}={_show(value)}" for column, value in values.items())


def _in_expected_zone(expected, got):
    """got written in expected's timezone, when both are instants, so the two read side by side:
    "expected 14:00Z, got 15:00Z" rather than "expected 14:00Z, got 10:00-05:00".
    """
    a, b = parse_time(expected), parse_time(got)
    if a is None or b is None or a.tzinfo is None or b.tzinfo is None:
        return got
    shown = b.astimezone(a.tzinfo).isoformat()
    return shown[:-6] + "Z" if expected.strip().endswith("Z") and shown.endswith("+00:00") else shown


def _diff_text(verdict):
    return "; ".join(f"{d.column}: expected {_show(d.expected)}, got {_show(_in_expected_zone(d.expected, d.got))}"
                     for d in verdict.diff)


def _table_rows(verdicts):
    """[agent, verified, mismatch, missing, ambiguous, unchecked] per agent."""
    rows = []
    for agent in sorted({verdict.action.agent for verdict in verdicts}):
        mine = [verdict.status for verdict in verdicts if verdict.action.agent == agent]
        rows.append([agent, *(mine.count(status) for status in STATUSES)])
    return rows


def _table(rows):
    width = max([len("agent"), *(len(row[0]) for row in rows)])
    lines = ["agent".ljust(width) + "".join(f"  {status}" for status in STATUSES)]
    for agent, *counts in rows:
        lines.append(agent.ljust(width) + "".join(f"  {n:>{len(status)}}" for n, status in zip(counts, STATUSES)))
    return lines


def _line(call_id, label, *parts):
    """One call's line, as its parts: the call id, a label, then what was found."""
    return [str(call_id), str(label), *(str(part) for part in parts if part)]


def _needs_attention(verdict):
    return verdict.status in ("mismatch", "missing") or verdict.duplicate_of is not None


def _attention_lines(verdict):
    call_id = verdict.action.call_id
    if verdict.status == "mismatch":
        yield _line(call_id, verdict.reason or "mismatch", _diff_text(verdict), *verdict.notes)
    elif verdict.status == "missing":
        yield _line(call_id, "missing", verdict.reason)
    if verdict.duplicate_of is not None:
        key = ", ".join(f"{column}={_show(value)}" for column, value in verdict.key.items())
        yield _line(call_id, "duplicate", f"same record as {verdict.duplicate_of} ({key})")


def _example_line(verdict):
    found = f"found by {', '.join(verdict.key)}" if verdict.found_by_fields else _values(verdict.key)
    return _line(verdict.action.call_id, found, _values(verdict.matched), *verdict.notes)


def _sample_sentence(attention, judged):
    """How often the agent's calls fail, from k misses in n calls; with none, the rule of three's bound."""
    if not judged:
        return "No call could be checked."
    if attention:
        return f"{attention} of {judged} checked calls need attention ({100 * attention / judged:.0f}%)."
    return f"No misses in {judged} calls: fewer than about 1 in {math.ceil(judged / 3)} fail."


def _plural(n, word):
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _window(verdicts, checked_at):
    checked = f"checked at {checked_at:%Y-%m-%d %H:%M} UTC"
    if not verdicts:
        return f"No calls, {checked}."
    by_time = sorted((v.action for v in verdicts), key=time_order)
    return f"{_plural(len(verdicts), 'call')} from {by_time[0].time} to {by_time[-1].time}, {checked}."


def _not_checked(skipped):
    """Calls of tools the setup doesn't check (read-only tools, usually), once per tool."""
    tools = Counter(v.action.tool for v in skipped)
    return ", ".join(f"{tool} \u00d7{n}" for tool, n in sorted(tools.items()))


def blocks(verdicts, checked_at, source=None, pulled=None, wrote=()):
    """The report for one look-back run as blocks; checked_at is a UTC datetime. source: the name the
    calls were stored under, when they were. pulled: what was pulled from a platform, when it was.
    wrote: what the run wrote to the team's accounts, as phrases ("wrote 3 verdicts onto the Retell calls").

    ("lead", [sentences]), ("table", heading, rows), ("lines", heading, [[call id, label, part, ...]], tone: bad, warn, muted or ok),
    ("text", sentence). Calls of tools with no check in the setup are listed once at the end and left
    out of everything else.
    """
    skipped = [verdict for verdict in verdicts if verdict.no_setup]
    verdicts = [verdict for verdict in verdicts if not verdict.no_setup]
    lead = []
    if verdicts and all(v.status == "verified" and not _needs_attention(v) for v in verdicts):
        lead.append("The checked call passed." if len(verdicts) == 1
                    else f"All {len(verdicts)} checked calls passed.")
    if pulled is not None:
        lead.append(pulled.summary())
    lead.append(_window(verdicts, checked_at))
    if source is not None:
        lead.append(f'Stored under source "{source}": a rerun skips calls already checked'
                    " (--recheck checks them again).")
    out = [("lead", lead), ("table", "Results per agent", _table_rows(verdicts))]

    attention = [verdict for verdict in verdicts if _needs_attention(verdict)]
    if attention:
        out.append(("lines", "Needs attention", [line for v in attention for line in _attention_lines(v)], "bad"))

    ambiguous = [verdict for verdict in verdicts if verdict.status == "ambiguous"]
    if ambiguous:
        out.append(("lines", "Changed by someone else after the call (not counted against the agent)",
                    [_line(v.action.call_id, v.reason, _diff_text(v), *v.notes) for v in ambiguous], "warn"))

    unchecked = [verdict for verdict in verdicts if verdict.status == "unchecked"]
    if unchecked:
        out.append(("lines", "Couldn't check", [_line(v.action.call_id, v.reason) for v in unchecked], "muted"))

    verified = [v for v in verdicts if v.status == "verified" and not _needs_attention(v)][:VERIFIED_EXAMPLES]
    if verified:
        out.append(("lines", "Verified examples", [_example_line(v) for v in verified], "ok"))

    # The rate is over the calls we could judge, and every call that needs attention is one of them.
    judged = [verdict for verdict in verdicts
              if verdict.status in ("verified", "mismatch", "missing") or _needs_attention(verdict)]
    out.append(("text", _sample_sentence(len(attention), len(judged))))
    if skipped:
        out.append(("text", f"Not checked (no setup for these tools): {_not_checked(skipped)}"))
    read = f"calls from {pulled.platform.capitalize()} and the records" if pulled is not None else "these files"
    if wrote:
        out.append(("text", f"Verilays read {read} and {' and '.join(wrote)}. It never called the agent's tools."))
    else:
        out.append(("text", f"Verilays only read {read}. It never called the agent's tools."))
    return out


def render(verdicts, checked_at, source=None, pulled=None, wrote=()):
    """The report as plain text, as the command line prints it."""
    lines = []
    for block in blocks(verdicts, checked_at, source=source, pulled=pulled, wrote=wrote):
        kind = block[0]
        if kind == "lead":
            lines += block[1]
        elif kind == "table":
            lines += ["", block[1], *_table(block[2])]
        elif kind == "lines":
            lines += ["", block[1], *("  ".join(parts) for parts in block[2])]
        else:
            lines += ["", block[1]]
    return "\n".join(lines)


def render_html(verdicts, checked_at, source=None, pulled=None, wrote=()):
    """The same report as an HTML fragment: every sentence and line of the text, with headings, a table
    and one list item per call. Classes: vl-lead, vl-table, vl-calls, vl-id, vl-label, vl-text.
    """
    e = html.escape
    out = []
    for block in blocks(verdicts, checked_at, source=source, pulled=pulled, wrote=wrote):
        kind = block[0]
        if kind == "lead":
            out += [f'<p class="vl-lead">{e(sentence)}</p>' for sentence in block[1]]
        elif kind == "table":
            head = "".join(f"<th>{e(name)}</th>" for name in ("agent", *STATUSES))
            body = "".join("<tr>" + f"<th>{e(row[0])}</th>" + "".join(f'<td data-label="{status}">{n}</td>' for status, n in zip(STATUSES, row[1:])) + "</tr>"
                           for row in block[2])
            out.append(f'<h3>{e(block[1])}</h3><div class="vl-scroll"><table class="vl-table">'
                       f"<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>")
        elif kind == "lines":
            items = "".join(f'<li><span class="vl-id">{e(parts[0])}</span> <span class="vl-label">{e(parts[1])}</span>'
                            + "".join(f" <span>{e(part)}</span>" for part in parts[2:]) + "</li>"
                            for parts in block[2])
            out.append(f'<h3><span class="vl-dot vl-{block[3]}" aria-hidden="true"></span>{e(block[1])}</h3>'
                       f'<ul class="vl-calls">{items}</ul>')
        else:
            out.append(f'<p class="vl-text">{e(block[1])}</p>')
    return "\n".join(out)
