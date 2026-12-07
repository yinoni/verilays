"""A tool's trust record: can it be relied on, judged by its own recent verdicts.

The call in code, the report, the MCP server and the worker all read it from here, so they agree.
"""
import dataclasses
import datetime
import math

import psycopg
from psycopg.rows import dict_row

from verilays.store import FINAL

NEEDS = 50  # how many counted actions the rule looks at
ALLOWED_FAILURES = 0

TRUSTED, NOT_TRUSTED, NEW = "trusted", "not_trusted", "new"
LABELS = {TRUSTED: "trusted", NOT_TRUSTED: "not trusted", NEW: "new"}

# A duplicate is a failure whatever its status: the write happened twice.
_FAILURE = "(a.duplicate_of IS NOT NULL OR a.status IN ('mismatch', 'missing', 'failed'))"
_COUNTED = f"{FINAL} AND ({_FAILURE} OR a.status IN ('verified', 'verified_late'))"
# We never found out how these ended, so they don't count either way. check_error is never final
# (a restarted worker checks it again) and is shown all the same.
_UNKNOWN = (f"a.duplicate_of IS NULL AND (a.status = 'check_error'"
            f" OR (a.status IN ('ambiguous', 'expired') AND {FINAL}))")


@dataclasses.dataclass(frozen=True)
class TrustRecord:
    """True only when the tool is trusted, so `if verilays.trusted("issue_refund"):` reads as it runs.

    The counts are over the newest `needs` counted actions. last_failure ({"status", "action_id", "at"})
    and clean_since look no further back than those.
    """
    state: str  # "trusted", "not_trusted" or "new"
    reason: str
    clean: int = 0
    failures: int = 0
    unknown: int = 0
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


def read(conn, tool, needs=NEEDS, allowed_failures=ALLOWED_FAILURES):
    """The tool's record, from a connection that returns dict rows."""
    window = conn.execute(
        f"SELECT a.action_id, a.status, a.duplicate_of, a.created_at, {_FAILURE} AS failure"
        f" FROM verilays_actions a WHERE a.action_type = %s AND {_COUNTED}"
        " ORDER BY a.created_at DESC, a.action_id LIMIT %s",
        (tool, needs),
    ).fetchall()
    # Unknowns from the same stretch of time as the window; all of them while the window isn't full.
    oldest = window[-1]["created_at"] if len(window) == needs else None
    unknown = conn.execute(
        f"SELECT count(*) AS n FROM verilays_actions a WHERE a.action_type = %s AND {_UNKNOWN}"
        + (" AND a.created_at >= %s" if oldest else ""),
        (tool, oldest) if oldest else (tool,),
    ).fetchone()["n"]
    return _judge(window, unknown, needs, allowed_failures)


def read_with_timeout(dsn, tool, seconds):
    """The record over a read-only connection that gives up on a store that is slow or silent."""
    # Set on the connection, not passed as options=, which would replace the DSN's own (a search_path, say).
    # connect_timeout ends an abandoned attempt instead of leaving it for psycopg's 130 seconds.
    with psycopg.connect(dsn, row_factory=dict_row, connect_timeout=max(2, math.ceil(seconds))) as conn:
        conn.read_only = True
        conn.execute(f"SET LOCAL statement_timeout = {max(int(seconds * 1000), 1)}")
        return read(conn, tool)


def summary_line(records):
    """"1,240 of 1,260 clean across 6 tools: 2 trusted, 1 not trusted, 3 new"."""
    records = list(records)
    clean = sum(record.clean for record in records)
    counted = clean + sum(record.failures for record in records)
    states = ", ".join(f"{sum(record.state == state for record in records)} {LABELS[state]}"
                       for state in (TRUSTED, NOT_TRUSTED, NEW))
    return f"{clean:,} of {counted:,} clean across {_plural(len(records), 'tool')}: {states}"


def _judge(window, unknown, needs, allowed_failures):
    """window: the newest counted actions, newest first."""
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
        reason = f"new: checked {_plural(len(window), 'time')}, needs {needs}"
    else:
        state = TRUSTED
        reason = f"{clean} of the last {len(window)} clean"

    return TrustRecord(
        state, reason, clean=clean, failures=len(failed), unknown=unknown, needs=needs,
        allowed_failures=allowed_failures,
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
