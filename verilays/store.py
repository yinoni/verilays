import datetime
import json
from functools import partial
import logging

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

log = logging.getLogger(__name__)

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

# Look-back rows name where they came from (e.g. "retell", "files"); decorator rows stay NULL.
ADD_SOURCE = """
ALTER TABLE verilays_actions ADD COLUMN IF NOT EXISTS source text
"""

# Find a look-back action again by its platform tool-call id within a source.
CREATE_SOURCE_SPAN_INDEX = """
CREATE INDEX IF NOT EXISTS verilays_actions_source_span
  ON verilays_actions (source, span_id) WHERE source IS NOT NULL
"""

# Non-JSON values (dates, Decimals, ...) are stored as their str().
_jsonb = partial(Jsonb, dumps=partial(json.dumps, default=str))


def create_table(dsn):
    try:
        with psycopg.connect(dsn) as conn:
            conn.execute(CREATE_TABLE)
            conn.execute(CREATE_INDEX)
            conn.execute(ADD_CHECKER_VERSION)
            conn.execute(ADD_SOURCE)
            conn.execute(CREATE_SOURCE_SPAN_INDEX)
    except Exception as e:
        log.warning("failed to create verilays tables: %s", e)

def insert_action(dsn, action_type, system, params, result, deadline=datetime.timedelta(minutes=1),
                  status="pending", error=None, check=None, run_id=None, span_id=None):
    # shortcut: one connection per call; add a pool if tool-call latency shows it.
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        conn.execute(
            """INSERT INTO verilays_actions
               (action_type, system, params, result, status, next_check_at, deadline_at, error, "check", run_id, span_id)
               VALUES (%s, %s, %s, %s, %s, now(), now() + %s, %s, %s, %s, %s)""",
            (action_type, system, _jsonb(params), _jsonb(result), status, deadline, error,
             _jsonb(check) if check else None, run_id, span_id),
        )


FINAL_LOOKBACK = ("verified", "mismatch", "missing", "ambiguous")


def find_lookback_action(dsn, source, span_id):
    """The existing look-back row for this source + tool-call id, or None."""
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        return conn.execute(
            "SELECT * FROM verilays_actions WHERE source = %s AND span_id = %s LIMIT 1",
            (source, span_id),
        ).fetchone()


def upsert_lookback_action(dsn, *, source, action_type, system, params, result, status, evidence,
                           run_id, span_id, created_at, checked_at, checker_version, attempts=1):
    """Insert or update a look-back verdict. deadline_at = created_at so the row is final immediately
    (except unchecked, which stays retryable)."""
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        existing = conn.execute(
            "SELECT action_id, status, attempts FROM verilays_actions"
            " WHERE source = %s AND span_id = %s LIMIT 1 FOR UPDATE",
            (source, span_id),
        ).fetchone()
        # Look-back is one check: the deadline is the call time, so report/webhook treat it as final.
        deadline_at = created_at
        if existing is None:
            conn.execute(
                """INSERT INTO verilays_actions
                   (action_type, system, params, result, status, evidence, "check",
                    run_id, span_id, source, attempts, next_check_at, deadline_at,
                    checker_version, created_at, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, NULL,
                           %s, %s, %s, %s, %s, %s,
                           %s, %s, %s)""",
                (action_type, system, _jsonb(params), _jsonb(result), status, _jsonb(evidence),
                 run_id, span_id, source, attempts, checked_at, deadline_at,
                 checker_version, created_at, checked_at),
            )
            return "inserted"
        conn.execute(
            """UPDATE verilays_actions SET
                 action_type = %s, system = %s, params = %s, result = %s, status = %s, evidence = %s,
                 run_id = %s, attempts = %s, next_check_at = %s, deadline_at = %s,
                 checker_version = %s, updated_at = %s,
                 -- Only a new verdict is news: a recheck that confirms the old one doesn't alert again.
                 notified = CASE WHEN status IS DISTINCT FROM %s THEN false ELSE notified END
               WHERE action_id = %s""",
            (action_type, system, _jsonb(params), _jsonb(result), status, _jsonb(evidence),
             run_id, attempts, checked_at, deadline_at, checker_version, checked_at,
             status, existing["action_id"]),
        )
        return "updated"


def link_lookback_duplicate(dsn, source, span_id, first_span_id):
    """Point a look-back row's duplicate_of at the row of the call it duplicates, so the report and the
    MCP server show it like any other duplicate."""
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "UPDATE verilays_actions SET duplicate_of ="
            " (SELECT action_id FROM verilays_actions WHERE source = %s AND span_id = %s LIMIT 1)"
            " WHERE source = %s AND span_id = %s",
            (source, first_span_id, source, span_id),
        )
