import datetime
import json
from functools import partial
import logging

import psycopg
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

# A final verdict can't change any more. verified_late, ambiguous, expired and failed are final when set.
# verified is final once the deadline passes. missing and mismatch are final once the late deadline
# passes (as long again after the deadline as the action had before it); before that, a later check
# can still find the write and make it verified_late.
# Written for the action table aliased as a.
FINAL = ("(a.status IN ('verified_late', 'ambiguous', 'expired', 'failed')"
         " OR (a.status = 'verified' AND a.deadline_at <= now())"
         " OR (a.status IN ('missing', 'mismatch')"
         "     AND a.deadline_at + (a.deadline_at - a.created_at) <= now()))")

# The tool's trust rule as it was when the action ran; NULL when it has none.
ADD_TRUST = """
ALTER TABLE verilays_actions ADD COLUMN IF NOT EXISTS trust jsonb
"""

# Non-JSON values (dates, Decimals, ...) are stored as their str().
_jsonb = partial(Jsonb, dumps=partial(json.dumps, default=str))


def create_table(dsn):
    try:
        with psycopg.connect(dsn) as conn:
            conn.execute(CREATE_TABLE)
            conn.execute(CREATE_INDEX)
            conn.execute(ADD_CHECKER_VERSION)
            conn.execute(ADD_TRUST)
    except Exception as e:
        log.warning("failed to create verilays tables: %s", e)

def insert_action(dsn, action_type, system, params, result, deadline=datetime.timedelta(minutes=1),
                  status="pending", error=None, check=None, run_id=None, span_id=None, trust=None):
    # Named only when there is a rule, so a store without the column still records every other action.
    column, placeholder, extra = (", trust", ", %s", (_jsonb(trust),)) if trust else ("", "", ())
    # shortcut: one connection per call; add a pool if tool-call latency shows it.
    try:
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            conn.execute(
                f"""INSERT INTO verilays_actions
                   (action_type, system, params, result, status, next_check_at, deadline_at, error, "check", run_id,
                    span_id{column})
                   VALUES (%s, %s, %s, %s, %s, now(), now() + %s, %s, %s, %s, %s{placeholder})""",
                (action_type, system, _jsonb(params), _jsonb(result), status, deadline, error,
                 _jsonb(check) if check else None, run_id, span_id, *extra),
            )
    except psycopg.errors.UndefinedColumn:
        if not trust:
            raise
        # The column couldn't be added (a role that doesn't own the table, say). Checking the action
        # matters more than saving its rule.
        log.warning("%s recorded without its trust rule: the store has no trust column", action_type)
        insert_action(dsn, action_type, system, params, result, deadline, status, error, check, run_id, span_id)
