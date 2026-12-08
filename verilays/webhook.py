"""JSON POSTs to the URL in VERILAYS_WEBHOOK_URL: each final failure, each change in a tool's trust,
each change to a sealed verdict, and each client's chain head. Every kind but the failure has an
`event` field.
"""
import dataclasses
import datetime
import json
import urllib.request

from verilays import trust
from verilays.platforms import describe

ENV = "VERILAYS_WEBHOOK_URL"

# A down webhook must not hold up the worker for long.
TIMEOUT_SECONDS = 5

# What went wrong, said after "The <tool> tool ".
WHAT_HAPPENED = {
    "missing": "said it wrote a record to {system}, but we never found it there,"
               " even after checking past the deadline.",
    "mismatch": "said it wrote a record to {system}, but the record there doesn't match"
                " what the tool was expected to write.",
    "ambiguous": "wrote a record to {system} and we verified it, but it changed or disappeared afterwards."
                 " Someone else may have changed it.",
    "expired": "said it wrote a record to {system}, but we couldn't check it:"
               " the check kept failing until the deadline.",
}


def explain(row):
    """The failure as a message a person reads, e.g.
    "The create_booking tool said it wrote a record to postgres:bookings, but the record there doesn't match ..."
    then what we looked up, each field's expected and got, when it ran, and its trace.
    """
    tool_name = row["action_type"]
    what_happened = WHAT_HAPPENED[row["status"]].format(system=row["system"])
    lines = [f"The {tool_name} tool {what_happened}", ""]

    # describe()'s first line is the status sentence, already said above.
    evidence_lines = describe(row["status"], row["evidence"]).split("\n")[1:]
    lines.extend(evidence_lines)
    if row["checker_version"]:
        lines.append(f"Checked by verilays {row['checker_version']}")
    if row["error"]:
        lines.append(f"The check's last error: {row['error']}")

    arguments = ", ".join(f"{name}={value}" for name, value in (row["params"] or {}).items())
    if arguments:
        lines.append(f"Called with {arguments}")
    called_at = f"{row['created_at']:%Y-%m-%d %H:%M:%S %Z}"
    deadline = f"{row['deadline_at']:%Y-%m-%d %H:%M:%S %Z}"
    lines.append(f"Called at {called_at}, deadline {deadline}, checked {row['attempts']} times.")
    if row["run_id"]:
        lines.append(f"Trace {row['run_id']}, span {row['span_id']}")
    lines.append(f"Action {row['action_id']}")
    return "\n".join(lines)


def payload(row, chain_entry=None):
    """text explains the failure for a person (Slack shows it as the message);
    the other fields are for code. run_id and span_id are null outside a trace.
    client is null for a call with none; chain_entry is {"seq", "hash"}, or null when it isn't sealed."""
    return {
        "text": explain(row),
        "action_id": row["action_id"],
        "tool_name": row["action_type"],
        "system": row["system"],
        "status": row["status"],
        "checker_version": row["checker_version"],
        "evidence": row["evidence"],
        "error": row["error"],
        "params": row["params"],
        "result": row["result"],
        "run_id": row["run_id"],
        "span_id": row["span_id"],
        "duplicate_of": row["duplicate_of"],
        "attempts": row["attempts"],
        "created_at": row["created_at"],
        "deadline_at": row["deadline_at"],
        "client": row.get("client"),
        "chain_entry": chain_entry,
    }


def recheck_payload(before, after, entry_hash):
    """A sealed verdict that changed. before and after are the two entries' contents. It is called a
    re-check only when a check made the change."""
    client, status, version = after["client"], after["status"], after["checker_version"]
    for_client = f" for {client}" if client else ""
    by = f" by verilays {version}" if version else ""
    change = (f"was {before['status']}, now {status}" if status != before["status"]
              else f"still {status}, with different details")
    if after["kind"] == "changed":
        event, what = "changed_without_check", "was changed with no new check by the worker"
    else:
        event, what = "recheck", f"was re-checked{by}"
    return {
        "event": event,
        "text": f"{after['tool']} action {after['action_id'][:8]}{for_client} {what}: {change}.",
        "client": client,
        "action_id": after["action_id"],
        "tool_name": after["tool"],
        "previous_status": before["status"],
        "status": status,
        "previous_checker_version": before["checker_version"],
        "checker_version": version,
        "chain_entry": {"seq": after["seq"], "hash": entry_hash},
    }


def head_payload(client, seq, head, final_at):
    """A chain's head: seq entries sealed, the newest with hash `head` and final at `final_at`."""
    when = datetime.datetime.fromisoformat(final_at).astimezone(datetime.timezone.utc)
    checks = "1 check" if seq == 1 else f"{seq} checks"
    return {
        "event": "chain_head",
        "text": f"{client or 'Calls with no client'}: {checks} sealed. Latest fingerprint {head},"
                f" {when.day} {when:%b %H:%M} UTC.",
        "client": client,
        "head": head,
        "entries": seq,
        "final_at": final_at,
    }


def explain_trust(tool_name, previous, record):
    """The change as a sentence or two, e.g. "issue_refund lost trust: mismatch on 3 Dec, ... It was trusted, ..."."""
    why = record.reason.removeprefix("new: ")
    if previous["state"] == trust.TRUSTED:
        return f"{tool_name} lost trust: {why}. It was trusted, {previous['reason']}."
    now = f"new: {why}" if record.state == trust.NEW else f"{trust.LABELS[record.state]}: {why}"
    return f"{tool_name} is {now}. It was {trust.LABELS[previous['state']]}."


def trust_payload(tool_name, previous, record):
    """previous: the saved {"state", "reason"}. record: the tool's trust.TrustRecord now."""
    return {
        "event": "trust_changed",  # failure messages have no event field
        "text": explain_trust(tool_name, previous, record),
        "tool_name": tool_name,
        "previous_state": previous["state"],
        **dataclasses.asdict(record),
    }


def send(url, row, chain_entry):
    """POST the row's failure to url. Raises if the webhook doesn't answer with a 2xx in time."""
    _post(url, payload(row, chain_entry))


def send_recheck(url, before, after, entry_hash):
    """POST a re-check to url. Raises like send."""
    _post(url, recheck_payload(before, after, entry_hash))


def send_head(url, client, seq, head, final_at):
    """POST a chain's head to url. Raises like send."""
    _post(url, head_payload(client, seq, head, final_at))


def send_trust(url, tool_name, previous, record):
    """POST the tool's change of trust to url. Raises like send."""
    _post(url, trust_payload(tool_name, previous, record))


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """urllib follows a 301, 302 or 303 with a GET that drops the message, so a login page answering 200
    would count as sent. Not following leaves the redirect an HTTPError, and the message unsent."""

    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirects)


def _post(url, message):
    # uuids and timestamps are sent as their str().
    body = json.dumps(message, default=str).encode()
    request = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
    # open raises HTTPError on a non-2xx answer.
    with _opener.open(request, timeout=TIMEOUT_SECONDS):
        pass
