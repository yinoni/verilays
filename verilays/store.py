import datetime
import json
import re
from enum import Enum
from functools import partial
import logging

import psycopg
from psycopg.rows import dict_row, tuple_row
from psycopg.types.json import Jsonb

log = logging.getLogger(__name__)


def plain_postgres_url(url):
    """postgresql+psycopg://… (SQLAlchemy's form, any driver) → postgresql://…, the form libpq reads.

    Any other URL comes back unchanged.
    """
    return re.sub(r"^postgres(ql)?\+\w+://", "postgresql://", url)


CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS verilays_actions (
    action_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id text,
    span_id text,
    action_type text NOT NULL,
    system text NOT NULL,
    entity_key text,
    params jsonb NOT NULL,
    result jsonb,
    error text,
    status text NOT NULL,
    evidence jsonb,
    "check" jsonb,
    checker_version text,
    duplicate_of uuid,
    attempts int NOT NULL DEFAULT 0,
    next_check_at timestamptz,
    deadline_at timestamptz NOT NULL,
    notified boolean NOT NULL DEFAULT false,
    otel_exported boolean NOT NULL DEFAULT false,
    client text,
    checked_as text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
)
"""

# The duplicate lookup reads one tool's rows from the last duplicate_window.
CREATE_INDEX = """
CREATE INDEX IF NOT EXISTS verilays_actions_type_created ON verilays_actions (action_type, created_at)
"""

# Stores created before checker_version existed get the column; verdicts already stored keep NULL.
ADD_CHECKER_VERSION = """
ALTER TABLE verilays_actions ADD COLUMN IF NOT EXISTS checker_version text
"""

# The client the action was for (verilays.client); NULL when it has none.
ADD_CLIENT = """
ALTER TABLE verilays_actions ADD COLUMN IF NOT EXISTS client text
"""

# VERDICT_MARK of what the worker's last check of the action wrote. A row whose values no longer give it
# was changed by something else.
ADD_CHECKED_AS = """
ALTER TABLE verilays_actions ADD COLUMN IF NOT EXISTS checked_as text
"""
# Written for the action table aliased as a, and worked out by Postgres, so it reads the values as stored.
VERDICT_MARK = "md5(jsonb_build_array(a.status, a.evidence, a.checker_version, a.duplicate_of)::text)"

# A final verdict can't change any more. verified_late, ambiguous, expired and failed are final when set.
# verified is final once the deadline passes. missing and mismatch are final once the late deadline
# passes (as long again after the deadline as the action had before it); before that, a later check
# can still find the write and make it verified_late.
# Written for the action table aliased as a. FINAL_BY says the same for a given time instead of now().
FINAL_BY = ("(a.status IN ('verified_late', 'ambiguous', 'expired', 'failed')"
            " OR (a.status = 'verified' AND a.deadline_at <= {now})"
            " OR (a.status IN ('missing', 'mismatch')"
            "     AND a.deadline_at + (a.deadline_at - a.created_at) <= {now}))")
FINAL = FINAL_BY.format(now="now()")

# The tool's trust rule as it was when the action ran; NULL when it has none.
ADD_TRUST = """
ALTER TABLE verilays_actions ADD COLUMN IF NOT EXISTS trust jsonb
"""

# Each tool's trust as the webhook was last told, so the worker sends a message only when it changes.
CREATE_TRUST_TABLE = """
CREATE TABLE IF NOT EXISTS verilays_trust (
    tool_name text PRIMARY KEY,
    state text NOT NULL,
    reason text NOT NULL
)
"""

# One row per sealed verdict or re-check (see chain.py). Rows are only ever added. client is '' for the default chain.
CREATE_CHAIN_TABLE = """
CREATE TABLE IF NOT EXISTS verilays_chain (
    client text NOT NULL DEFAULT '',
    seq bigint NOT NULL,
    kind text NOT NULL,
    action_id uuid NOT NULL,
    replaces bigint,
    content text NOT NULL,
    prev_hash text NOT NULL,
    hash text NOT NULL,
    written_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (client, seq)
)
"""

# An action's verdict is sealed once.
CREATE_CHAIN_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS verilays_chain_verdict ON verilays_chain (action_id) WHERE kind = 'verdict'
"""

# One action's entries, and the re-checks to announce.
CREATE_CHAIN_ACTION_INDEX = """
CREATE INDEX IF NOT EXISTS verilays_chain_action ON verilays_chain (action_id, seq)
"""
CREATE_CHAIN_RECHECK_INDEX = """
CREATE INDEX IF NOT EXISTS verilays_chain_recheck ON verilays_chain (client, seq) WHERE replaces IS NOT NULL
"""

# The re-check entries the webhook has taken, so each is announced once. The chain itself is never updated.
CREATE_NOTICES_TABLE = """
CREATE TABLE IF NOT EXISTS verilays_notices (
    client text NOT NULL,
    seq bigint NOT NULL,
    sent_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (client, seq)
)
"""

# Each chain's head as the webhook was last told ('' is the default chain). sent_at is NULL until one is sent.
CREATE_HEADS_TABLE = """
CREATE TABLE IF NOT EXISTS verilays_heads (
    client text PRIMARY KEY,
    seq bigint,
    hash text,
    sent_at timestamptz
)
"""

# Stores created before the OTLP export existed get the column; their final rows are then exported once.
ADD_OTEL_EXPORTED = """
ALTER TABLE verilays_actions ADD COLUMN IF NOT EXISTS otel_exported boolean NOT NULL DEFAULT false
"""


def _json_default(value):
    """A value json can't write: an Enum as its value, what the tool writes to the column;
    anything else (dates, Decimals, ...) as its str()."""
    if isinstance(value, Enum):
        return value.value
    return str(value)


_jsonb = partial(Jsonb, dumps=partial(json.dumps, default=_json_default))


# What a store may be missing, by the name the column or index has once it is there.
UPGRADES = {
    "verilays_actions_type_created": CREATE_INDEX,
    "checker_version": ADD_CHECKER_VERSION,
    "otel_exported": ADD_OTEL_EXPORTED,
    "trust": ADD_TRUST,
    "client": ADD_CLIENT,
    "checked_as": ADD_CHECKED_AS,
}

PRESENT = """
SELECT attname FROM pg_attribute WHERE attrelid = 'verilays_actions'::regclass AND NOT attisdropped
UNION ALL
SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
 WHERE i.indrelid = 'verilays_actions'::regclass
"""


def create_table(dsn):
    """Create the action table, or add what an older one lacks. Never raises."""
    try:
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            upgrade(conn)
    except Exception as e:
        log.warning("failed to create verilays tables: %s", e)


def upgrade(conn, lock_timeout="2s"):
    """create_table on a connection the caller has open, in a transaction of its own.

    A store that is up to date is only read, so an app's start never waits behind a query or a worker
    that is using the table, and needs no right to change it.
    """
    with conn.transaction(), conn.cursor(row_factory=tuple_row) as cursor:
        # An upgrade needs the table to itself for a moment. Give up rather than hold up the caller, and
        # every write queued behind this request; the next start or worker pass tries again.
        cursor.execute("SELECT set_config('lock_timeout', %s, true)", [lock_timeout])
        if cursor.execute("SELECT to_regclass('verilays_actions')").fetchone()[0] is None:
            cursor.execute(CREATE_TABLE)
        present = {name for (name,) in cursor.execute(PRESENT)}
        for name, statement in UPGRADES.items():
            if name not in present:
                cursor.execute(statement)
    # In a transaction of its own: a role that may not create tables still gets the upgrades above.
    with conn.transaction(), conn.cursor(row_factory=tuple_row) as cursor:
        if cursor.execute("SELECT to_regclass('verilays_trust')").fetchone()[0] is None:
            cursor.execute(CREATE_TRUST_TABLE)
    with conn.transaction(), conn.cursor(row_factory=tuple_row) as cursor:
        if cursor.execute("SELECT to_regclass('verilays_chain')").fetchone()[0] is None:
            cursor.execute(CREATE_CHAIN_TABLE)
            cursor.execute(CREATE_CHAIN_INDEX)
            cursor.execute(CREATE_CHAIN_ACTION_INDEX)
            cursor.execute(CREATE_CHAIN_RECHECK_INDEX)
    with conn.transaction(), conn.cursor(row_factory=tuple_row) as cursor:
        if cursor.execute("SELECT to_regclass('verilays_notices')").fetchone()[0] is None:
            cursor.execute(CREATE_NOTICES_TABLE)
    with conn.transaction(), conn.cursor(row_factory=tuple_row) as cursor:
        if cursor.execute("SELECT to_regclass('verilays_heads')").fetchone()[0] is None:
            cursor.execute(CREATE_HEADS_TABLE)


def insert_action(dsn, action_type, system, params, result, deadline=datetime.timedelta(minutes=1),
                  status="pending", error=None, check=None, run_id=None, span_id=None, trust=None, client=None):
    """Insert one action and return its row, as the worker reads it.
    None when it can't be recorded, with a warning."""
    # Named only when there is a value, so a store without the column still records every other action.
    optional = {name: value for name, value in
                (("trust", _jsonb(trust) if trust else None), ("client", client)) if value is not None}
    columns = "".join(f", {name}" for name in optional)
    placeholders = ", %s" * len(optional)
    # shortcut: one connection per call; add a pool if tool-call latency shows it.
    try:
        with psycopg.connect(dsn, connect_timeout=5, row_factory=dict_row) as conn:
            return conn.execute(
                f"""INSERT INTO verilays_actions
                   (action_type, system, params, result, status, next_check_at, deadline_at, error, "check", run_id,
                    span_id{columns})
                   VALUES (%s, %s, %s, %s, %s, now(), now() + %s, %s, %s, %s, %s{placeholders}) RETURNING *""",
                (action_type, system, _jsonb(params), _jsonb(result), status, deadline, error,
                 _jsonb(check) if check else None, run_id, span_id, *optional.values()),
            ).fetchone()
    except psycopg.errors.UndefinedColumn as e:
        # A column couldn't be added (a role that doesn't own the table, say).
        if client is not None and '"client"' in str(e):
            # Never record it without its client: it would be sealed in the default chain, where a
            # proof can show it to another client.
            log.warning("%s runs but is not checked: the store has no client column yet. Start the worker of"
                        " this version, or call verilays.init as the table's owner", action_type)
            return
        if not trust:
            raise
        # Checking the action matters more than saving its rule.
        log.warning("%s recorded without its trust rule: the store has no trust column", action_type)
        return insert_action(dsn, action_type, system, params, result, deadline, status, error, check, run_id,
                             span_id, client=client)
