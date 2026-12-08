import asyncio
import collections
import concurrent.futures
import contextlib
import contextvars
import dataclasses
import datetime
import functools
import inspect
import json
import logging
import re
import socket
import threading
import time
from collections.abc import Callable

from verilays import store
from verilays import trust as trust_records
from verilays.checks import CHECKER_VERSION, CheckResult, ConfigError, by_column, check_with_finder
from verilays.systems import SYSTEMS
from verilays.systems.google_calendar import GoogleCalendarCheck
from verilays.systems.mysql import MySQLCheck
from verilays.systems.postgres import PostgresCheck
from opentelemetry import trace

__version__ = CHECKER_VERSION

log = logging.getLogger(__name__)
_dsn = None

registry = {}
# Each decorated tool's trust rule in this process: the default rule when it names none.
rules = {}

_UNITS = {"s": "seconds", "m": "minutes", "h": "hours"}

# The client the running code works for (see client()).
_client = contextvars.ContextVar("verilays_client", default=None)
# The name is part of the chain table's primary key, and Postgres limits how long an index entry may be.
_MAX_CLIENT_LENGTH = 200


def parse_duration(text: str) -> datetime.timedelta:
    """"10s", "5m", "1h" → a timedelta. Anything else raises ValueError."""
    match = re.fullmatch(r"(\d+)([smh])", text) if isinstance(text, str) else None
    if match is None:
        raise ValueError(f"deadline must look like '10s', '5m' or '1h', got {text!r}")
    amount, unit = match.groups()
    return datetime.timedelta(**{_UNITS[unit]: int(amount)})


def init(dsn: str) -> None:
    global _dsn
    dsn = store.plain_postgres_url(dsn)
    store.create_table(dsn)
    _dsn = dsn


def _usable(name):
    """Whether Postgres can store this as a client's name."""
    if not (isinstance(name, str) and 0 < len(name) <= _MAX_CLIENT_LENGTH and "\0" not in name):
        return False
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate, which json.loads lets through
        return False
    return True


class client:
    """Actions recorded inside `with verilays.client("clinic-a"):` belong to that client, and are sealed
    into that client's own chain. It follows async code, and the innermost block wins. It also decorates
    a function or an async function, for the length of each call.

    A name that isn't a non-empty str of at most 200 characters records no client, with a warning.
    """

    def __init__(self, name: str):
        self._name = name

    def __enter__(self):
        self._block = _client_block(self._name)
        return self._block.__enter__()

    def __exit__(self, *error):
        return self._block.__exit__(*error)

    def __call__(self, fn):
        if inspect.isgeneratorfunction(fn) or inspect.isasyncgenfunction(fn):
            log.warning("%s is a generator, so verilays.client(...) can't follow it: open the block inside it,"
                        " around the tool call", fn.__name__)
            return fn
        # A block of its own for each call, so calls running side by side don't share one.
        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def wrapper(*args, **kwargs):
                with _client_block(self._name):
                    return await fn(*args, **kwargs)
        else:
            @functools.wraps(fn)
            def wrapper(*args, **kwargs):
                with _client_block(self._name):
                    return fn(*args, **kwargs)
        return wrapper


@contextlib.contextmanager
def _client_block(name):
    if not _usable(name):
        # Fail open: the tool still runs and is checked, in the default chain.
        log.warning("actions here are recorded with no client: its name must be a str of 1 to %d characters,"
                    " got %.80r", _MAX_CLIENT_LENGTH, name)
        name = None
    token = _client.set(name)
    try:
        yield
    finally:
        # A block left from another context than it was entered in (a streamed response, say) can't be
        # reset from here, and leaving it must not raise in the caller's code.
        with contextlib.suppress(ValueError):
            _client.reset(token)


def trusted(tool_name: str, *, timeout: str = "1s") -> trust_records.TrustRecord:
    """Can this tool be relied on right now? True when trusted, and .reason says why.

    It never raises. A history that can't be read within timeout (at most 1h) answers not trusted.
    """
    try:
        seconds = min(parse_duration(timeout).total_seconds(), 3600)
    except (ValueError, OverflowError):
        return trust_records.unreadable(f"timeout must look like '1s' or '5s', got {timeout!r}")
    dsn = _dsn
    if dsn is None:
        return trust_records.unreadable("verilays.init(dsn) was never called")

    answer, lines = [], []
    given_up = threading.Event()

    def connected(line):
        lines.append(line)
        if given_up.is_set():  # it took so long to connect that nobody is waiting any more
            raise TimeoutError("connected after the timeout")

    def read():
        try:
            # A tool this process doesn't decorate is judged by its saved rule.
            answer.append(trust_records.read_with_timeout(dsn, tool_name, seconds, rules.get(tool_name),
                                                          connected))
        except Exception as e:
            log.warning("couldn't read the history of %s: %s", tool_name, e)

    # In a thread, so the wait is bounded even while connecting: libpq won't go below 2 seconds there.
    try:
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        reader.join(seconds)
        if reader.is_alive():
            # A network that went silent would hold the read, in the customer's app, until TCP gives up
            # hours later. Shutting the socket down ends it now; statement_timeout can't, from the far side.
            given_up.set()
            for line in lines:
                with contextlib.suppress(OSError):
                    line.shutdown(socket.SHUT_RDWR)
    except Exception as e:  # e.g. no thread left to start
        log.warning("couldn't read the history of %s: %s", tool_name, e)
    return answer[0] if answer else trust_records.unreadable("couldn't read the history")


def _record(type, system, arguments, result, deadline, status="pending", error=None, check=None, run_id=None,
            span_id=None, saved_fields=None, trust=None, client=None):
    if _dsn is None:
        log.warning("%s not recorded: verilays.init(dsn) was never called", type)
        return
    if arguments is None:  # _arguments already warned why
        return
    if check is not None and saved_fields is None:
        [lookup] = check["lookup_field"].values()
        saved_fields = (lookup, tuple(check["fields_to_compare"].values()))
    if saved_fields is not None:
        lookup, compared_arguments = saved_fields
        saved_names = {lookup, *compared_arguments}
        arguments = {k: v for k, v in arguments.items() if k in saved_names}
        result = {lookup: result[lookup]} if isinstance(result, dict) and lookup in result else None
    try:
        return store.insert_action(_dsn, type, system, arguments, result, deadline, status=status,
                                   error=error, check=check, run_id=run_id, span_id=span_id, trust=trust, client=client)
    except Exception as e:
        log.warning("insert record error: %s", e)

# The outcomes of this run's check_now tools, read by the note the LLM gets next. None: no run collects them.
_checks = contextvars.ContextVar("verilays_checks", default=None)
_warned_no_run = set()

# How long check_now looks for the write; one that lands later is not_confirmed_yet, and the worker still finds it.
CHECK_NOW_SECONDS = 2
CHECK_NOW_INTERVAL_SECONDS = 0.2

# check_now's connections, one dict per system (URL → connection), kept for the whole process.
# A system's checks take turns on its lock, since a connection isn't safe to use from two threads at once.
# shortcut: a lock per system, so a stuck database delays the system's other databases; a lock per URL if that bites.
_connections = collections.defaultdict(dict)
_locks = collections.defaultdict(threading.Lock)
# Runs each check, so a stuck one can't hold the tool past CHECK_NOW_SECONDS: it finishes in the background.
_check_pool = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="verilays-check-now")


def _run_checks(name):
    """The run's list to add this tool's outcome to, or None (with a warning, once per tool) when no run collects."""
    checks = _checks.get()
    if checks is None and name not in _warned_no_run:
        _warned_no_run.add(name)
        log.warning("%s has check_now but isn't checked right away: no run collects the outcomes "
                    "(add verilays.langgraph.Summary(), or call verilays.start_run() before your own agent loop)", name)
    return checks


def _verify_once(system, check, verify, row):
    if verify is not None:
        return verify(row["params"], row["result"], row)
    connections = _connections[system]
    with _locks[system]:
        try:
            return SYSTEMS[system](check, connections)(row["params"], row["result"], row)
        finally:
            # A worker skips a database that failed until its next pass; here the next try reconnects.
            for url in [url for url, conn in connections.items() if conn is None]:
                del connections[url]


def _check_now(name, system, check, verify, row):
    """Check the write right after the tool returns, with the worker's check, on the row the worker will read.

    {"tool", "status", "evidence"}, where status is confirmed, looks_wrong (evidence has the diff) or
    not_confirmed_yet. Nothing is stored: the worker still checks the action and gives the final verdict.
    Never raises, and never takes much longer than CHECK_NOW_SECONDS: a missing setting, a database
    that's down or a check that's stuck is not_confirmed_yet, with a warning.
    """
    outcome = {"tool": name, "status": "not_confirmed_yet", "evidence": {}}
    if row is None:  # not recorded; _record already warned why
        return outcome
    stop_at = time.monotonic() + CHECK_NOW_SECONDS
    last, error = None, None
    while True:
        future = _check_pool.submit(_verify_once, system, check, verify, row)
        try:
            res = future.result(timeout=max(stop_at - time.monotonic(), 0))
            if not isinstance(res, CheckResult):
                raise TypeError(f"check returned {res!r}, not a CheckResult")
        except Exception as e:
            if not future.done():  # the window ended during this try
                break
            if isinstance(e, ConfigError):  # trying again won't help
                log.warning("%s not checked right away: %s", name, e)
                return outcome
            # A dropped connection (say, closed while idle) reconnects on the next try.
            error = e
        else:
            last, error = res, None
            if res.status == "verified":
                return {**outcome, "status": "confirmed", "evidence": res.evidence}
            if res.status == "mismatch":
                return {**outcome, "status": "looks_wrong", "evidence": res.evidence}
        if time.monotonic() >= stop_at:
            break
        time.sleep(CHECK_NOW_INTERVAL_SECONDS)
    if error is not None:
        log.warning("%s not checked right away: %r", name, error)
    elif last is None:
        log.warning("%s not checked right away: the check took longer than %ss", name, CHECK_NOW_SECONDS)
    return {**outcome, "evidence": last.evidence if last else {}}


def start_run() -> None:
    """Collect the check_now outcomes of the run that starts next, for summary().

    For your own agent loop, or a hand-built LangGraph graph: call it before the loop, or before
    graph.invoke, so every step adds to this one list. A list created inside a graph step stays in that step.
    """
    _checks.set([])


_STATUS_TEXT = {"confirmed": "confirmed", "not_confirmed_yet": "not confirmed yet",
                "looks_wrong": "looks wrong, not final"}


def summary(outcomes: list | None = None) -> str | None:
    """The run's check_now outcomes as one note for the LLM, or None when there are none.

    Without outcomes, reads the run's list and empties it, so each outcome is sent once. Shows what the
    tool was asked to write, never what the database holds: a value read back could carry instructions to the LLM.
    """
    if outcomes is None:
        checks = _checks.get()
        if not checks:
            return None
        outcomes = checks.copy()
        checks.clear()
    lines = []
    for outcome in outcomes:
        try:
            lines.append(_describe_outcome(outcome))
        except Exception as e:
            log.warning("check_now outcome left out of the summary: %r (%r)", outcome, e)
    if not lines:
        return None
    return "[Verilays, automatic check, not from the user]\n" + "\n".join(lines)


def _describe_outcome(outcome):
    """book (id 42): looks wrong, not final: time expected "19:00", differs"""
    evidence = outcome["evidence"]
    key = evidence.get("key") or {}
    key_text = ", ".join(f"{field} {value}" for field, value in key.items())
    name = f"{outcome['tool']} ({key_text})" if key_text else outcome["tool"]
    status_text = _STATUS_TEXT[outcome["status"]]
    line = f"{name}: {status_text}"
    diff = evidence.get("diff") or {}
    if outcome["status"] == "looks_wrong" and diff:
        fields = []
        for field, values in diff.items():
            expected = json.dumps(values["expected"], default=str)
            fields.append(f"{field} expected {expected}, differs")
        line += ": " + "; ".join(fields)
    return line


def _client_of(tool_name, arguments, client_from):
    """The client of this call: the one whose block it runs in, or the one its client_from argument names,
    which work moved to a thread or resumed after a restart still has. When the two differ, one of them is
    wrong and the action goes to neither: in the wrong client's chain, that client's proof would show it.
    """
    in_block = _client.get()
    if client_from is None or arguments is None:
        return in_block
    named = arguments.get(client_from)
    if not _usable(named):
        log.warning("%s: its %r argument doesn't name a client: a str of 1 to %d characters, got %.80r",
                    tool_name, client_from, _MAX_CLIENT_LENGTH, named)
        return in_block
    if in_block is not None and named != in_block:
        log.warning("%s recorded with no client: it ran for %r, but its %r argument says %r",
                    tool_name, in_block, client_from, named)
        return None
    return named


def _current_trace_ids():
    """The caller's OTel/Langfuse (trace id, span id), or (None, None) when the tool runs outside a trace.

    The span id is the current span: with Langfuse's LangChain handler, the tool call itself.
    """
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return None, None
    trace_id = format(ctx.trace_id, "032x")
    span_id = format(ctx.span_id, "016x")
    return trace_id, span_id

def _arguments(name, bound, from_state):
    """The arguments the check reads: the tool's own, or with from_state the fields of its first argument.

    A LangGraph node takes one state: a dict or TypedDict, a dataclass, or a Pydantic model.
    Any other state gives None, so the call isn't recorded, with a warning.
    """
    if not from_state:
        return dict(bound.arguments)
    state = next(iter(bound.arguments.values()), None)
    if isinstance(state, dict):
        return dict(state)
    if dataclasses.is_dataclass(state) and not isinstance(state, type):
        return {field.name: getattr(state, field.name) for field in dataclasses.fields(state)}
    if hasattr(state, "model_dump"):
        return state.model_dump()
    log.warning("%s runs but is not checked: its state must be a dict, dataclass or Pydantic model, got %r",
                name, state)
    return None

def _action(tool_name: str | None = None, *, system: str, verify: Callable | None = None, check: dict | None = None,
           deadline: str = "1m", from_state: bool = False,
           saved_fields: tuple[str, tuple[str, ...]] | None = None, trust: dict | None = None,
           check_now: bool = False, client_from: str | None = None) -> Callable:
    """With check (saved in the row), the worker needs no app code; without it, verify is required.

    tool_name: the function's name when left out; pass it when the agent knows the tool by another name.

    deadline: how long the worker keeps looking for the write before the action is missing.

    from_state: read the checked fields from the first argument (a LangGraph node's state).
    saved_fields: the lookup name and the argument names to keep for a finder-based check.

    trust: {"needs": 100, "allowed_failures": 1, "since": "2026-12-07"}, each optional: the tool is
    trusted with at most allowed_failures failures in its newest `needs` checked actions since then.
    check_now: also check the write right after the tool returns, for the run's note to the LLM (see _check_now).
    The tool's return value doesn't change.

    client_from: the argument (with from_state, the state field) that names the client, for calls that no
    verilays.client block reaches. Use one your code fills in, never one the model chooses.
    """
    deadline = parse_duration(deadline)
    if check is None:
        if not callable(verify):
            raise TypeError(f"verify must be a function, got {verify!r}")
        inspect.signature(verify).bind(None, None, None)  # the worker calls verify(params, result, row)

    def decorate(fn):
        name = tool_name or fn.__name__
        sig = inspect.signature(fn)
        if client_from is not None and not from_state and client_from not in sig.parameters:
            return _leave_unchecked(fn, tool_name,
                                    f"client_from names {client_from!r}, which {fn.__name__} doesn't take")
        rule, saved_rule = _trust_rule(name, trust)
        rules[name] = rule
        if verify is not None:
            registry[name] = {"system": system, "verify": verify}

        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def wrapper(*args, **kwargs):
                run_id, span_id = _current_trace_ids()
                bound = sig.bind(*args, **kwargs)
                bound.apply_defaults()
                arguments = _arguments(name, bound, from_state)
                of_client = _client_of(name, arguments, client_from)
                try:
                    result = await fn(*args, **kwargs)  # the only real difference: await
                except Exception as e:
                    _record(name, system, arguments, None, deadline, status="failed", error=repr(e),
                            check=check, run_id=run_id, span_id=span_id, saved_fields=saved_fields,
                            trust=saved_rule, client=of_client)
                    raise
                row = _record(name, system, arguments, result, deadline, check=check, run_id=run_id,
                              span_id=span_id, saved_fields=saved_fields, trust=saved_rule, client=of_client)
                if check_now and (checks := _run_checks(name)) is not None:
                    # In a thread: the check blocks, and the event loop must keep running other calls.
                    checks.append(await asyncio.to_thread(_check_now, name, system, check, verify, row))
                return result
        else:
            @functools.wraps(fn)
            def wrapper(*args, **kwargs):
                run_id, span_id = _current_trace_ids()
                bound = sig.bind(*args, **kwargs)
                bound.apply_defaults()
                arguments = _arguments(name, bound, from_state)
                of_client = _client_of(name, arguments, client_from)
                try:
                    result = fn(*args, **kwargs)
                except Exception as e:
                    _record(name, system, arguments, None, deadline, status="failed", error=repr(e),
                            check=check, run_id=run_id, span_id=span_id, saved_fields=saved_fields,
                            trust=saved_rule, client=of_client)
                    raise
                row = _record(name, system, arguments, result, deadline, check=check, run_id=run_id,
                              span_id=span_id, saved_fields=saved_fields, trust=saved_rule, client=of_client)
                if check_now and (checks := _run_checks(name)) is not None:
                    checks.append(_check_now(name, system, check, verify, row))
                return result

        return wrapper

    return decorate


def _trust_rule(name, trust):
    """(the rule the app judges by, what to save with each action)."""
    if trust is None:
        return trust_records.Rule(), None
    # Fail open: a mistake here must not stop the tool or its check.
    try:
        rule = trust_records.parse_rule(trust)
    except Exception as e:
        log.warning("%s is judged by the default trust rule: %s", name, e)
        return trust_records.Rule(), None
    return rule, rule.saved()


def _leave_unchecked(fn, tool_name, error):
    name = tool_name or fn.__name__
    log.warning("%s runs but is not checked: %s", name, error)
    return fn


def _postgres(tool_name: str | None = None, *, table: str, db: str | None = None, url_env: str | None = None,
              lookup_field: str | dict, fields_to_compare: list[str] | dict | None = None,
              deadline: str = "1m", duplicate_window: str = "1m", exists: bool = True,
              expected: dict | None = None, from_state: bool = False,
              trust: dict | None = None, check_now: bool = False,
              client_from: str | None = None) -> Callable:
    """The worker reads the database's URL from VERILAYS_POSTGRES and checks the row with pg_row_matches.

    db: only when the agent writes to more than one database; db="crm" reads VERILAYS_POSTGRES_CRM instead.
    url_env: the NAME of the variable the agent already connects with, not its value:
    url_env="DATABASE_URL" reads DATABASE_URL instead. Only the name is saved, never the URL.

    lookup_field: "id", or {"id": "booking_id"} when the tool returns (or takes) the id under another name.
    fields_to_compare: ["room"] when the argument and the column share a name,
    {"room_id": "room"} (column: argument) when they don't.
    duplicate_window: an earlier call with the same fields_to_compare values within this time
    marks the later one as its duplicate.
    exists=False: for a delete tool, verified once the row with lookup_field is gone.
    expected: {"status": "cancelled"} for values the tool sets that aren't its arguments;
    a field in both fields_to_compare and expected is checked against expected.
    check_now: also check the write right after the tool returns, for the run's note to the LLM.
    """
    if fields_to_compare is None:
        fields_to_compare = []
    # Fail open: a mistake here must not break the tool, only leave it unchecked.
    try:
        parse_duration(deadline)
        parse_duration(duplicate_window)
        check = PostgresCheck(db=db, url_env=url_env, table=table, lookup_field=lookup_field,
                              fields_to_compare=fields_to_compare, duplicate_window=duplicate_window, exists=exists, expected=expected)
    except (TypeError, ValueError) as e:
        error = e  # `e` is cleared when the except block ends
        return lambda fn: _leave_unchecked(fn, tool_name, error)

    record = _action(tool_name, system="postgres", check=dataclasses.asdict(check), deadline=deadline,
                     from_state=from_state, trust=trust,
                     check_now=check_now, client_from=client_from)

    return _require_arguments(record, tool_name, check.fields_to_compare.values(), from_state)


def _mysql(tool_name: str | None = None, *, table: str, db: str | None = None, url_env: str | None = None,
           lookup_field: str | dict, fields_to_compare: list[str] | dict | None = None,
           deadline: str = "1m", duplicate_window: str = "1m", exists: bool = True,
           expected: dict | None = None, from_state: bool = False,
           trust: dict | None = None, check_now: bool = False,
           client_from: str | None = None) -> Callable:
    """The worker reads the database's URL from VERILAYS_MYSQL and checks the row with mysql_row_matches.

    db: only when the agent writes to more than one database; db="crm" reads VERILAYS_MYSQL_CRM instead.
    url_env: the NAME of the variable the agent already connects with, not its value:
    url_env="DATABASE_URL" reads DATABASE_URL instead. Only the name is saved, never the URL.

    lookup_field: "id", or {"id": "booking_id"} when the tool returns (or takes) the id under another name.
    fields_to_compare: ["room"] when the argument and the column share a name,
    {"room_id": "room"} (column: argument) when they don't.
    duplicate_window: an earlier call with the same fields_to_compare values within this time
    marks the later one as its duplicate.
    exists=False: for a delete tool, verified once the row with lookup_field is gone.
    expected: {"status": "cancelled"} for values the tool sets that aren't its arguments;
    a field in both fields_to_compare and expected is checked against expected.
    check_now: also check the write right after the tool returns, for the run's note to the LLM.
    """
    if fields_to_compare is None:
        fields_to_compare = []
    # Fail open: a mistake here must not break the tool, only leave it unchecked.
    try:
        parse_duration(deadline)
        parse_duration(duplicate_window)
        check = MySQLCheck(db=db, url_env=url_env, table=table, lookup_field=lookup_field,
                           fields_to_compare=fields_to_compare, duplicate_window=duplicate_window, exists=exists, expected=expected)
    except (TypeError, ValueError) as e:
        error = e  # `e` is cleared when the except block ends
        return lambda fn: _leave_unchecked(fn, tool_name, error)

    record = _action(tool_name, system="mysql", check=dataclasses.asdict(check), deadline=deadline,
                     from_state=from_state, trust=trust,
                     check_now=check_now, client_from=client_from)

    return _require_arguments(record, tool_name, check.fields_to_compare.values(), from_state)


def _google_calendar(tool_name: str | None = None, *, calendar: str | None = None, lookup_field: str | None = None,
                     fields_to_compare: list[str] | dict, deadline: str = "1m", from_state: bool = False,
                     trust: dict | None = None, check_now: bool = False,
                     client_from: str | None = None) -> Callable:
    """The worker reads the calendar's id from VERILAYS_GOOGLE_CALENDAR and checks the event in it.

    calendar: only when the agent books into more than one calendar; calendar="support" reads
    VERILAYS_GOOGLE_CALENDAR_SUPPORT instead.
    lookup_field: "event_id" when the tool returns (or takes) the event's id under that name.
    Without it, the event is found by its start time and attendee email.
    fields_to_compare: ["start", "attendee_email"] when the arguments share the event fields' names,
    {"start": "start_time"} (event field: argument) when they don't.
    The fields: start, end, title, attendee_email, attendee_name.
    check_now: also check the event right after the tool returns, for the run's note to the LLM.
    """
    # Fail open: a mistake here must not break the tool, only leave it unchecked.
    try:
        parse_duration(deadline)
        check = GoogleCalendarCheck(calendar=calendar, lookup_field=lookup_field, fields_to_compare=fields_to_compare)
    except (TypeError, ValueError) as e:
        error = e  # `e` is cleared when the except block ends
        return lambda fn: _leave_unchecked(fn, tool_name, error)

    compared_arguments = tuple(check.fields_to_compare.values())
    record = _action(tool_name, system="google_calendar", check=dataclasses.asdict(check), deadline=deadline,
                     from_state=from_state, saved_fields=(check.lookup_field, compared_arguments), trust=trust,
                     check_now=check_now, client_from=client_from)

    return _require_arguments(record, tool_name, compared_arguments, from_state)


def _require_arguments(record, tool_name, compared_arguments, from_state=False):
    def decorate(fn):
        if not from_state:
            takes = inspect.signature(fn).parameters
            missing = [argument for argument in compared_arguments if argument not in takes]
            if missing:
                error = f"fields_to_compare names {missing}, which {fn.__name__} doesn't take"
                return _leave_unchecked(fn, tool_name, error)
        return record(fn)

    return decorate


def _custom(tool_name: str | None = None, *, find: Callable | None = None,
            lookup_field: str | dict | None = None, fields_to_compare: list[str] | dict | None = None,
            verify: Callable | None = None, system: str = "custom", deadline: str = "1m",
            trust: dict | None = None, check_now: bool = False,
            client_from: str | None = None) -> Callable:
    """Look up a dict by key in the app and compare fields with the tool's arguments.

    lookup_field takes its value from the result first, then the arguments. Use
    fields_to_compare={"record_field": "argument"} when the names differ.
    Load the module with --app so the worker can call find or verify.
    check_now: also run the check right after the tool returns, for the run's note to the LLM.
    """
    if find is None and lookup_field is None and fields_to_compare is None:
        return _action(tool_name, system=system, verify=verify, deadline=deadline, trust=trust,
                       check_now=check_now, client_from=client_from)

    try:
        if verify is not None or not callable(find):
            raise TypeError("pass a callable find or a verify function")
        parse_duration(deadline)
        if not isinstance(lookup_field, (str, dict)):
            raise TypeError("lookup_field must be a str or dict")
        if fields_to_compare is not None and not isinstance(fields_to_compare, (list, dict)):
            raise TypeError("fields_to_compare must be a list or dict")
        lookup = by_column(lookup_field)
        compare = dict(by_column(fields_to_compare or []))
        if len(lookup) != 1:
            raise ValueError("lookup_field must name one field")
        for field, argument in (*lookup.items(), *compare.items()):
            if not isinstance(field, str) or not isinstance(argument, str):
                raise TypeError("field and argument names must be str")
    except (TypeError, ValueError) as exc:
        error = exc
        return lambda fn: _leave_unchecked(fn, tool_name, error)

    [lookup_name] = lookup.values()
    compared_arguments = tuple(compare.values())
    record = _action(tool_name, system=system, verify=check_with_finder(find, lookup_name, compare),
                     deadline=deadline, saved_fields=(lookup_name, compared_arguments), trust=trust,
                     check_now=check_now, client_from=client_from)
    return _require_arguments(record, tool_name, compared_arguments)


class _Action:
    """Record actions with a built-in Postgres or MySQL check or an app-provided finder or verifier."""
    __call__ = staticmethod(_action)
    postgres = staticmethod(_postgres)
    mysql = staticmethod(_mysql)
    google_calendar = staticmethod(_google_calendar)
    custom = staticmethod(_custom)


action = _Action()


class _LangGraph:
    """verilays.langgraph(...) and verilays.langgraph.postgres(...), for a LangGraph node.

    The same as verilays.action, except the checked fields are read from the node's state, its first argument.
    A new system added to _Action gets its line here too.
    """
    __call__ = staticmethod(functools.partial(_action, from_state=True))
    postgres = staticmethod(functools.partial(_postgres, from_state=True))
    mysql = staticmethod(functools.partial(_mysql, from_state=True))
    google_calendar = staticmethod(functools.partial(_google_calendar, from_state=True))

    def __getattr__(self, name):
        # Summary and summary_node import langchain, an optional dependency: loaded on first use.
        if name in ("Summary", "summary_node"):
            from verilays import langgraph_summary
            return getattr(langgraph_summary, name)
        raise AttributeError(name)


langgraph = _LangGraph()
