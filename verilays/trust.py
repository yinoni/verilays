"""A tool's trust record: can it be relied on, judged by its own recent verdicts.

The call in code, the report, the MCP server and the worker all read it from here, so they agree.
"""
import dataclasses
import datetime
import math
import socket

import psycopg
from psycopg.rows import dict_row

from verilays.store import FINAL

NEEDS = 50  # how many counted actions the rule looks at
ALLOWED_FAILURES = 0
MAX_NEEDS = 100_000

TRUSTED, NOT_TRUSTED, NEW = "trusted", "not_trusted", "new"
LABELS = {TRUSTED: "trusted", NOT_TRUSTED: "not trusted", NEW: "new"}

# A duplicate is a failure whatever its status: the write happened twice.
_FAILURE = "(a.duplicate_of IS NOT NULL OR a.status IN ('mismatch', 'missing', 'failed'))"
_COUNTED = f"{FINAL} AND ({_FAILURE} OR a.status IN ('verified', 'verified_late'))"
# We never found out how these ended, so they don't count either way. check_error is never final
# (a restarted worker checks it again) and is shown all the same.
_UNKNOWN = (f"a.duplicate_of IS NULL AND (a.status = 'check_error'"
            f" OR (a.status IN ('ambiguous', 'expired') AND {FINAL}))")
# Pending, and a verdict that can still change. It isn't counted yet, but it may become a failure.
# A check_error is unknown instead, unless it repeats an earlier action: that one will count as a failure.
_WAITING = f"(a.status <> 'check_error' OR a.duplicate_of IS NOT NULL) AND NOT {FINAL}"


@dataclasses.dataclass(frozen=True)
class Rule:
    """At most allowed_failures failures in the newest `needs` counted actions, counting from since."""
    needs: int = NEEDS
    allowed_failures: int = ALLOWED_FAILURES
    since: datetime.datetime | None = None

    def saved(self):
        """As stored with each action."""
        return {"needs": self.needs, "allowed_failures": self.allowed_failures,
                "since": self.since.isoformat() if self.since else None}


def parse_rule(value):
    """{"needs": 100, "allowed_failures": 1, "since": "2026-12-07"}, each optional → a Rule.

    Anything else raises ValueError.
    """
    if not isinstance(value, dict):
        raise ValueError(f"trust must be a dict, got {value!r}")
    unknown = set(value) - {"needs", "allowed_failures", "since"}
    if unknown:
        raise ValueError(f"trust has no setting {sorted(map(str, unknown))}")
    settings = {key: setting for key, setting in value.items() if setting is not None}
    needs = _whole_number(settings, "needs", NEEDS, 1)
    allowed = _whole_number(settings, "allowed_failures", ALLOWED_FAILURES, 0)
    if needs > MAX_NEEDS:
        raise ValueError(f"needs must be at most {MAX_NEEDS:,}, got {needs!r}")
    if allowed >= needs:  # the tool would be trusted with every action failing
        raise ValueError(f"allowed_failures must be less than needs ({needs}), got {allowed}")
    return Rule(needs, allowed, _moment(settings["since"]) if "since" in settings else None)


def _whole_number(settings, key, default, lowest):
    number = settings.get(key, default)
    if type(number) is not int or number < lowest:  # not bool, which is an int too
        raise ValueError(f"{key} must be a whole number of at least {lowest}, got {number!r}")
    return number


def _moment(since):
    """A date or timestamp, as text or as an object, read as UTC when it has no zone."""
    if isinstance(since, str):
        since = datetime.datetime.fromisoformat(since)
    elif isinstance(since, datetime.date) and not isinstance(since, datetime.datetime):
        since = datetime.datetime.combine(since, datetime.time())
    if not isinstance(since, datetime.datetime):
        raise ValueError(f"since must be a date or an ISO timestamp, got {since!r}")
    since = since if since.tzinfo else since.replace(tzinfo=datetime.timezone.utc)
    try:  # converted here, so a date that falls off the calendar in UTC is a bad rule, not a crash later
        return since.astimezone(datetime.timezone.utc)
    except OverflowError:
        raise ValueError(f"since is out of range: {since.isoformat()}") from None


def saved_rule(conn, tool):
    """The rule saved with the tool's newest action; the defaults when it saved none."""
    # to_jsonb, so a store from before the trust column reads as having no rule.
    row = conn.execute(
        "SELECT to_jsonb(a) -> 'trust' AS trust FROM verilays_actions a WHERE a.action_type = %s"
        " ORDER BY a.created_at DESC, a.action_id LIMIT 1",
        (tool,),
    ).fetchone()
    if row is None or row["trust"] is None:
        return Rule()
    try:
        return parse_rule(row["trust"])
    except (ValueError, TypeError):
        return Rule()


@dataclasses.dataclass(frozen=True)
class TrustRecord:
    """True only when the tool is trusted, so `if verilays.trusted("issue_refund"):` reads as it runs.

    The counts are over the newest `needs` counted actions, and last_failure ({"status", "action_id", "at"})
    looks no further back than those. clean_since is when the current clean run began, however long ago.
    """
    state: str  # "trusted", "not_trusted" or "new"
    reason: str
    clean: int = 0
    failures: int = 0
    unknown: int = 0
    waiting: int = 0
    needs: int = NEEDS
    allowed_failures: int = ALLOWED_FAILURES
    since: str | None = None
    last_failure: dict | None = None
    clean_since: str | None = None

    def __bool__(self):
        return self.state == TRUSTED


def unreadable(why):
    """The answer when there is no history to judge: not trusted, the safe side."""
    return TrustRecord(NOT_TRUSTED, f"not trusted: {why}")


def read(conn, tool, rule=None):
    """The tool's record, from a connection that returns dict rows. Without rule, the saved one."""
    rule = rule or saved_rule(conn, tool)
    after = " AND a.created_at >= %s" if rule.since else ""
    window = conn.execute(
        f"SELECT a.action_id, a.status, a.duplicate_of, a.created_at, {_FAILURE} AS failure"
        f" FROM verilays_actions a WHERE a.action_type = %s AND {_COUNTED}{after}"
        " ORDER BY a.created_at DESC, a.action_id LIMIT %s",
        (tool, *([rule.since] if rule.since else []), rule.needs),
    ).fetchall()
    # Unknown and waiting actions from the same stretch of time as the window; all since the start while
    # it isn't full. An older one can't change the verdict, whatever it turns out to be.
    start = window[-1]["created_at"] if len(window) == rule.needs else rule.since
    others = conn.execute(
        f"SELECT count(*) FILTER (WHERE {_UNKNOWN}) AS unknown, count(*) FILTER (WHERE {_WAITING}) AS waiting"
        " FROM verilays_actions a WHERE a.action_type = %s" + (" AND a.created_at >= %s" if start else ""),
        (tool, start) if start else (tool,),
    ).fetchone()
    record = _judge(window, others["unknown"], others["waiting"], rule)
    if len(window) == rule.needs and not record.failures:  # the clean run may go back further than these
        start = _clean_run_start(conn, tool, rule)
        if start:
            record = dataclasses.replace(record, clean_since=start.isoformat())
    return record


def _clean_run_start(conn, tool, rule):
    """When the first counted action after the tool's newest failure was recorded.

    None when none is later than it, which takes actions recorded at the very same moment.
    """
    counted = f"FROM verilays_actions a WHERE a.action_type = %s AND {_COUNTED}" + (
        " AND a.created_at >= %s" if rule.since else "")
    values = (tool, *([rule.since] if rule.since else []))
    # shortcut: with no failure this reads back through the tool's whole history (about 60 ms per million
    # actions); add an index on failures if trusted() gets near its timeout.
    first = conn.execute(
        f"SELECT a.created_at {counted} AND a.created_at >"
        f" COALESCE((SELECT max(a.created_at) {counted} AND {_FAILURE}), '-infinity')"
        " ORDER BY a.created_at LIMIT 1",
        values * 2,
    ).fetchone()
    return first["created_at"] if first else None


def read_all(conn):
    """{tool: record} for every tool in the store, by name, each under its saved rule."""
    rows = conn.execute("SELECT DISTINCT action_type FROM verilays_actions").fetchall()
    return {tool: read(conn, tool) for tool in sorted(row["action_type"] for row in rows)}


def read_with_timeout(dsn, tool, seconds, rule=None, connected=lambda line: None):
    """The record over a read-only connection that gives up on a store that is slow or silent.

    connected gets a second handle on the connection's socket: a caller that stops waiting shuts it down.
    """
    # Set on the connection, not passed as options=, which would replace the DSN's own (a search_path, say).
    # connect_timeout ends an abandoned attempt instead of leaving it for psycopg's 130 seconds.
    with psycopg.connect(dsn, row_factory=dict_row, connect_timeout=max(2, math.ceil(seconds))) as conn, \
            socket.socket(fileno=socket.dup(conn.fileno())) as line:
        connected(line)
        conn.read_only = True
        conn.execute(f"SET LOCAL statement_timeout = {max(int(seconds * 1000), 1)}")
        return read(conn, tool, rule)


def summary_line(records):
    """"1,240 of 1,260 clean across 6 tools: 2 trusted, 1 not trusted, 3 new"."""
    records = list(records)
    clean = sum(record.clean for record in records)
    counted = clean + sum(record.failures for record in records)
    states = ", ".join(f"{sum(record.state == state for record in records)} {LABELS[state]}"
                       for state in (TRUSTED, NOT_TRUSTED, NEW))
    return f"{clean:,} of {counted:,} clean across {_plural(len(records), 'tool')}: {states}"


def _judge(window, unknown, waiting, rule):
    """window: the newest counted actions, newest first."""
    needs, allowed_failures = rule.needs, rule.allowed_failures
    failed = [row for row in window if row["failure"]]
    clean = len(window) - len(failed)
    last = failed[0] if failed else None
    clean_run = window[:window.index(last)] if last else window

    if len(failed) > allowed_failures:
        state = NOT_TRUSTED
        reason = (f"{_label(last)} on {_day(last['created_at'])}, action {str(last['action_id'])[:8]}:"
                  f" {_plural(len(failed), 'failure')} in the last {len(window)}, allows {allowed_failures}")
    elif len(window) < needs:
        state = NEW
        start = f" since {_day(rule.since)}" if rule.since else ""
        reason = f"new: checked {_plural(len(window), 'time')}{start}, needs {needs}"
    else:
        state = TRUSTED
        reason = f"{clean} of the last {len(window)} clean"

    return TrustRecord(
        state, reason, clean=clean, failures=len(failed), unknown=unknown, waiting=waiting, needs=needs,
        allowed_failures=allowed_failures, since=rule.since.isoformat() if rule.since else None,
        last_failure={"status": _label(last), "action_id": str(last["action_id"]),
                      "at": last["created_at"].isoformat()} if last else None,
        clean_since=clean_run[-1]["created_at"].isoformat() if clean_run else None,
    )


def _label(row):
    return "duplicate" if row["duplicate_of"] is not None else row["status"]


def _day(moment):
    moment = moment.astimezone(datetime.timezone.utc)
    return f"{moment.day} {moment:%b}"


def _plural(n, noun):
    return f"{n:,} {noun}" if n == 1 else f"{n:,} {noun}s"
