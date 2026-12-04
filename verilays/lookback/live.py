"""Live records for look-back: read-only Postgres or Google Calendar, same env as the worker."""
import os
import time
from dataclasses import replace

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from verilays.checks import ConfigError
from verilays.systems.postgres import CHECK_TIMEOUT_SECONDS, VERILAYS_POSTGRES_ENV

from .compare import _answer_value, check_action
from .normalize import normalize
from .types import Verdict

DEFAULT_RATE = 5.0


class RateLimiter:
    def __init__(self, per_second=DEFAULT_RATE):
        self._min_interval = (1.0 / per_second) if per_second and per_second > 0 else 0.0
        self._last = 0.0

    def wait(self):
        if self._min_interval <= 0:
            return
        now = time.monotonic()
        delay = self._min_interval - (now - self._last)
        if delay > 0:
            time.sleep(delay)
        self._last = time.monotonic()


def _postgres_env(db):
    """The worker's variable for this database: VERILAYS_POSTGRES, or VERILAYS_POSTGRES_<DB> for `db`."""
    return f"{VERILAYS_POSTGRES_ENV}_{db.upper()}" if db else VERILAYS_POSTGRES_ENV


class PostgresConnections:
    """One read-only connection per database for the whole run, with the worker's timeouts, so a
    stuck database fails the lookup in seconds instead of hanging the command.
    """

    def __init__(self):
        self._open = {}

    def get(self, db=None):
        env = _postgres_env(db)
        if env not in self._open:
            if env not in os.environ:
                raise ConfigError(f"{env} is not set; set it to the URL of the database to check")
            self._open[env] = psycopg.connect(
                os.environ[env], row_factory=dict_row, autocommit=True,
                connect_timeout=CHECK_TIMEOUT_SECONDS,
                options=f"-c statement_timeout={CHECK_TIMEOUT_SECONDS}s -c default_transaction_read_only=on",
            )
        return self._open[env]

    def close(self):
        for conn in self._open.values():
            conn.close()
        self._open.clear()


def _columns(setup):
    cols = set(setup.fields_to_compare) | set(setup.expected)
    if setup.lookup_field:
        cols.update(setup.lookup_field)
    if setup.last_changed:
        cols.add(setup.last_changed)
    if setup.status_column:
        cols.add(setup.status_column)
    return cols or {"*"}


def fetch_postgres_records(action, setup, limiter, connections):
    """0–2 matching rows as plain dicts, for the pure comparer."""
    if not setup.table:
        raise ValueError(f"tool {action.tool}: system postgres needs table")
    limiter.wait()
    cols = _columns(setup)
    col_sql = (sql.SQL("*") if cols == {"*"}
               else sql.SQL(", ").join(sql.Identifier(c) for c in cols))

    if setup.lookup_field:
        [(column, name)] = setup.lookup_field.items()
        value = _answer_value(action, name)
        if normalize(value) is None:
            if setup.find_by_fields:
                return _fetch_postgres_by_fields(action, setup, connections, col_sql)
            return []
        query = sql.SQL("SELECT {cols} FROM {table} WHERE {col} = %s LIMIT 2").format(
            cols=col_sql, table=sql.Identifier(setup.table), col=sql.Identifier(column),
        )
        return [dict(r) for r in connections.get(setup.db).execute(query, (value,)).fetchall()]
    return _fetch_postgres_by_fields(action, setup, connections, col_sql)


def _fetch_postgres_by_fields(action, setup, connections, col_sql=None):
    if col_sql is None:
        cols = _columns(setup)
        col_sql = (sql.SQL("*") if cols == {"*"}
                   else sql.SQL(", ").join(sql.Identifier(c) for c in cols))
    key = {column: action.arguments.get(argument) for column, argument in setup.fields_to_compare.items()}
    if not key:
        return []
    where = sql.SQL(" AND ").join(
        sql.SQL("{} IS NOT DISTINCT FROM %s").format(sql.Identifier(column)) for column in key
    )
    query = sql.SQL("SELECT {cols} FROM {table} WHERE {where} LIMIT 2").format(
        cols=col_sql, table=sql.Identifier(setup.table), where=where,
    )
    return [dict(r) for r in connections.get(setup.db).execute(query, list(key.values())).fetchall()]


def event_as_record(event):
    """One Google Calendar event → a records row (keeps cancelled events for cancelled-later)."""
    start = (event.get("start") or {}).get("dateTime") or (event.get("start") or {}).get("date")
    end = (event.get("end") or {}).get("dateTime") or (event.get("end") or {}).get("date")
    # A list, so one expected email matches when it's among the guests (the clinic's own address too).
    emails = [a["email"] for a in event.get("attendees") or [] if a.get("email")]
    return {
        "id": event.get("id"),
        "event_id": event.get("id"),
        "start": start,
        "end": end,
        "title": event.get("summary"),
        "attendee_email": emails,
        "attendee_emails": emails,
        "last_modified": event.get("updated"),
        "status": event.get("status"),
    }


def fetch_google_calendar_records(action, setup, limiter, service=None, calendar_id=None):
    """Fetch the event(s) this action should have written. `service` is injectable for tests."""
    from verilays.systems import google_calendar as gcal

    limiter.wait()
    if service is None:
        service = gcal._service()
    if calendar_id is None:
        env = gcal.VERILAYS_GOOGLE_CALENDAR_ENV
        if env not in os.environ:
            raise ConfigError(f"{env} is not set; set it to the id of the calendar to check")
        calendar_id = os.environ[env]

    records = []
    if setup.lookup_field:
        [(column, name)] = setup.lookup_field.items()
        event_id = _answer_value(action, name)
        if normalize(event_id) is None:
            if not setup.find_by_fields:
                return []  # the comparer reports "no id in the answer"
            return _find_google_by_fields(action, setup, service, calendar_id, gcal)
        try:
            event = service.events().get(calendarId=calendar_id, eventId=event_id).execute()
        except gcal.HttpError as e:
            if e.resp.status in (404, 410):
                return []
            raise
        # Keep cancelled events so look-back can report cancelled later.
        return [event_as_record(event)]

    return _find_google_by_fields(action, setup, service, calendar_id, gcal)


def _find_google_by_fields(action, setup, service, calendar_id, gcal):
    """No event id: find the event by its start and a guest's email (the worker's find)."""
    compare = setup.fields_to_compare
    start = action.arguments.get(compare.get("start", "start"))
    email_argument = compare.get("attendee_email") or compare.get("attendee_emails") or "attendee_email"
    email = action.arguments.get(email_argument)
    if normalize(start) is None or normalize(email) is None:
        # Can't look: "couldn't check", not "missing" counted against the agent.
        raise ValueError("finding a calendar event without its id needs the call's start and attendee email")
    events = gcal._find_events(service, calendar_id, start, email)
    return [event_as_record(e) for e in events]


def check_live(action, setup, limiter=None, *, connections=None, postgres_records=None, google_events=None,
               google_service=None):
    """One live look-back check. connections: a run's PostgresConnections (one is opened and closed for
    this call when not given). Test hooks: postgres_records / google_events / google_service.
    """
    limiter = limiter or RateLimiter()
    system = (setup.system or "").split(":")[0]
    try:
        if system == "postgres":
            if postgres_records is not None:
                return check_action(action, setup, postgres_records)
            own = connections is None
            connections = connections or PostgresConnections()
            try:
                return check_action(action, setup, fetch_postgres_records(action, setup, limiter, connections))
            finally:
                if own:
                    connections.close()
        if system == "google_calendar":
            live_setup = setup
            if setup.status_column is None:
                live_setup = replace(setup, status_column="status",
                                     cancelled_value=setup.cancelled_value or "cancelled",
                                     last_changed=setup.last_changed or "last_modified")
            elif setup.last_changed is None:
                live_setup = replace(setup, last_changed="last_modified")
            if google_events is not None:
                # Flat records (tests) or raw Google event dicts.
                if google_events and "last_modified" in google_events[0]:
                    records = google_events
                else:
                    records = [event_as_record(e) for e in google_events]
            else:
                records = fetch_google_calendar_records(action, live_setup, limiter, service=google_service)
            return check_action(action, live_setup, records)
    except Exception as e:
        return Verdict(action, "unchecked", f"the lookup raised: {e}")
    return Verdict(action, "unchecked", f"unknown live system {setup.system!r}")
