import datetime
import json
import logging
import os
import urllib.error
import uuid

import psycopg
from psycopg.rows import dict_row

import verilays
from verilays import chain, otel, store, trust, webhook
from verilays.checks import CHECKER_VERSION, CheckResult, ConfigError, DatabaseDown
from verilays.platforms import PLATFORMS
from verilays.systems import SYSTEMS
from verilays.systems.mysql import MySQLCheck
from verilays.systems.postgres import PostgresCheck
from verilays.store import _jsonb

log = logging.getLogger("verilays")

# Row checks whose saved check carries fields_to_compare + duplicate_window.
_ROW_CHECKS = {"postgres": PostgresCheck, "mysql": MySQLCheck}


def _verify_from_check(row, connections):
    if row["system"] not in SYSTEMS:
        raise ConfigError(f"unknown system {row['system']!r}; known: {', '.join(SYSTEMS)}")

    fn = SYSTEMS[row["system"]]

    return fn(row["check"], connections)


# Verdicts on the agent. pending and check_error aren't; failed is written by the SDK and never checked.
SCORED_STATUSES = {"verified", "verified_late", "mismatch", "missing", "ambiguous", "expired"}


def _late_deadline(row):
    """When checking stops for a missing or mismatch action: as long again after the deadline
    as the action had before it (twice the deadline, from creation). A correct write found
    by then is verified_late instead of missing, so a slow queue doesn't read as a lost write.
    """
    return row["deadline_at"] + (row["deadline_at"] - row["created_at"])


def _open_platforms():
    platforms = []
    for platform in PLATFORMS:
        if platform.env not in os.environ:
            continue
        try:
            platforms.append(platform())
        except Exception as e:
            log.warning("%s is set but %s didn't start, so no verdicts go there: %r", platform.env, platform.name, e)
    return platforms


def _send_verdict(platform, row, status, evidence):
    # A platform being down must not stop the check; Postgres still has the verdict.
    try:
        platform.send(row, status, evidence)
    except Exception as e:
        log.warning("action %s → %s not sent to %s: %r", row["action_id"], status, platform.name, e)
        return
    log.info("action %s → %s sent to %s", row["action_id"], status, platform.name)


def _flush(platform):
    try:
        platform.flush()
    except Exception as e:
        log.warning("%s flush failed, this pass's verdicts may not have reached it: %r", platform.name, e)


BATCH_SIZE = 100

# How long after a chain's head was sent before it is sent again: sooner when the chain moved.
HEAD_AFTER_MOVING = datetime.timedelta(minutes=5)
HEAD_WHEN_QUIET = datetime.timedelta(hours=1)


def run_once(now=None):
    """Check every pending action, every verified before its deadline_at, and every missing or
    mismatch before its late deadline (see _late_deadline), once per pass,
    in batches of BATCH_SIZE, one transaction per batch.

    Found → verified or mismatch. Not found → stays pending until deadline_at, then missing.
    A mismatch is checked again until its late deadline, so a later correct check makes it
    verified, or verified_late when the correct write only shows up after deadline_at.
    A missing action is also checked again until its late deadline: a write that lands late
    but correct becomes verified_late (with the seconds it was first seen after the deadline),
    and only a write still absent then stays missing for good.
    A verified before deadline_at is checked again; if it no longer checks out, someone else
    changed it after the agent's write, so it becomes ambiguous (final), never a failure.
    A check that raises keeps the row's status until its late deadline, then expired.
    Every verdict that is final by now is then sealed into the chain (see chain.py).
    A sealed verdict that has changed since is added to the chain as a re-check, never rewritten.
    With VERILAYS_WEBHOOK_URL set, every final failure is then sent there once (see _notify),
    so is every change in a tool's trust (see _notify_trust) and every re-check (see _notify_rechecks),
    and each chain's head (see _notify_heads).
    With an OTLP exporter set, every final verdict in a trace is then sent as a span once (see _export_spans).
    """
    # A row that stays pending must not come back in this pass, so each batch starts after the last one.
    after = (datetime.datetime.min.replace(tzinfo=datetime.timezone.utc), uuid.UUID(int=0))
    connections = {}
    platforms = _open_platforms()
    exporter = otel.open_exporter()
    try:
        with psycopg.connect(verilays._dsn, row_factory=dict_row) as conn:
            # An upgrade needs the table to itself, which an app starting during a pass doesn't get. Nothing
            # is held here yet, so add what is missing now. An up to date store is only read. A short wait:
            # the app's writes queue behind it, and the next pass tries again.
            try:
                store.upgrade(conn, lock_timeout="100ms")
            except psycopg.Error as e:
                log.warning("failed to create verilays tables: %s", e)
            if now is None:
                # deadline_at was set by the database's clock, so compare with that clock too:
                # a worker whose clock runs ahead would otherwise mark rows missing too early.
                # Its own transaction, or every batch below would nest inside it and keep its locks.
                with conn.transaction():
                    now = conn.execute("SELECT now()").fetchone()["now"]
            while True:
                # The row locks are held until the batch commits, so a second worker skips these rows.
                with conn.transaction():
                    rows = conn.execute(
                        "SELECT * FROM verilays_actions"
                        " WHERE (status = 'pending'"
                        " OR (status = 'verified' AND deadline_at > %s)"
                        " OR (status IN ('missing', 'mismatch')"
                        "     AND deadline_at + (deadline_at - created_at) > %s))"
                        " AND (created_at, action_id) > (%s, %s)"
                        " ORDER BY created_at, action_id LIMIT %s FOR UPDATE SKIP LOCKED",
                        (now, now, *after, BATCH_SIZE),
                    ).fetchall()
                    sealed = _sealed(conn, rows)
                    # shortcut: one query per row; batch per table (WHERE id = ANY(...))
                    # when pending rows reach the thousands.
                    for row in rows:
                        if row["action_id"] not in sealed:
                            _check_row(conn, row, now, connections, platforms)
                if len(rows) < BATCH_SIZE:
                    break
                last = rows[-1]
                after = (last["created_at"], last["action_id"])
            try:
                chain.seal(conn, now)
            except Exception as e:
                log.warning("verdicts not sealed this pass, retrying next pass: %r", e)
            webhook_url = os.environ.get(webhook.ENV)
            if webhook_url:
                answered = _notify(conn, now, webhook_url)
                try:
                    _notify_trust(conn, webhook_url, sending=answered)
                except Exception as e:
                    log.warning("trust changes not checked this pass: %r", e)
                try:
                    _notify_rechecks(conn, webhook_url)
                except Exception as e:
                    log.warning("re-checks not announced this pass: %r", e)
                try:
                    _notify_heads(conn, webhook_url, now)
                except Exception as e:
                    log.warning("chain heads not sent this pass: %r", e)
            if exporter:
                _export_spans(conn, now, exporter)
    finally:
        for checked_db in connections.values():
            if checked_db is not None:
                checked_db.close()
        for platform in platforms:
            _flush(platform)
        if exporter:
            exporter.shutdown()


def _sealed(conn, rows):
    """The ids among rows whose verdict is already in the chain, so it is settled and not checked again.

    That happens when another worker, or a pass that started later, sealed it while this pass still
    counted its deadline as ahead. A row set back to pending is checked again.
    """
    ids = [row["action_id"] for row in rows if row["status"] != "pending"]
    if not ids:
        return set()
    try:
        with conn.transaction():
            return chain.sealed_among(conn, ids)
    except psycopg.Error as e:  # no chain table: nothing is sealed, and checks go on
        log.warning("couldn't read the chain: %r", e)
        return set()


def _first_seen(conn, action_id):
    """chain.first_seen, or None when there is no chain to read."""
    try:
        with conn.transaction():
            return chain.first_seen(conn, action_id)
    except Exception as e:  # no chain table, or an entry that can't be read: checks go on
        log.warning("couldn't read the chain: %r", e)
        return None


def _check_row(conn, row, now, connections, platforms=()):
    entry = verilays.registry.get(row["action_type"])
    if row["check"] is None and entry is None:
        log.warning("action %s/%s skipped: type not registered",
                    row["action_id"], row["action_type"])
        return

    attempt = row["attempts"] + 1
    past_deadline = now >= row["deadline_at"]
    # Each branch sets what it learned; columns it doesn't touch keep the row's old value.
    error = row["error"]
    evidence = row["evidence"]
    duplicate_of = row["duplicate_of"]
    checker_version = row["checker_version"]
    if row["attempts"] == 0:
        duplicate_of = _find_earlier_duplicate(conn, row)
    try:
        verify = _verify_from_check(row, connections) if row["check"] else entry["verify"]
        res = verify(row["params"], row["result"], row)
        if not isinstance(res, CheckResult):
            raise TypeError(f"check returned {res!r}, not a CheckResult")
    except DatabaseDown as e:
        log.info("action %s/%s skipped until the next pass: %s",
                 row["action_id"], row["action_type"], e)
        return
    except ConfigError as e:
        # A verified stays verified: check_error rows go back to pending when the worker restarts.
        status = "verified" if row["status"] == "verified" else "check_error"
        error = str(e)
        log.warning("action %s/%s → %s: %s (fix the worker's config and restart it)",
                    row["action_id"], row["action_type"], status, e)
    except Exception as e:
        # We never found out, so this is expired, not missing: don't blame the agent.
        # Inside the late window the row keeps its status, so a check that recovers
        # can still find the late write; only past the late deadline is it expired.
        past_late_deadline = now >= _late_deadline(row)
        status = "expired" if past_late_deadline else row["status"]
        if past_late_deadline:
            checker_version = CHECKER_VERSION  # this worker produced the expired verdict
        error = repr(e)
        log.warning("action %s/%s check raised → %s (attempt %d)",
                    row["action_id"], row["action_type"], status, attempt, exc_info=True)
    else:
        evidence = res.evidence
        checker_version = res.checker_version
        status = _next_status(row["status"], res.status, past_deadline)
        # The check couldn't tell (two records match, say). Like a check that raised, the row keeps its
        # status until the late deadline and is then expired; otherwise it would stay pending for good.
        if row["status"] != "verified" and res.status not in ("verified", "mismatch", "not_found"):
            if now >= _late_deadline(row):
                status, error = "expired", f"the check couldn't decide: {res.evidence or res.status}"
            else:
                status, evidence, checker_version = row["status"], row["evidence"], row["checker_version"]
        # exists=False: a row the tool should have deleted and that outlived the deadline is wrong, not missing.
        if status == "missing" and res.evidence.get("still_exists"):
            status = "mismatch"

        if status == "ambiguous":
            evidence = {**res.evidence, "changed_after_verify": True}

        if status == "verified_late":
            # A sealed action checked again is looked up long after its deadline: when it was first
            # seen right is what its chain says, not now.
            before = _first_seen(conn, row["action_id"])
            if before and before["status"] != "verified_late":
                status = "verified"
            else:
                # When the write was first seen, as seconds after the deadline: the row's
                # updated_at is the same moment, but the gap is what a reader asks for.
                late_by = before["evidence"]["late_by_seconds"] if before else int(
                    (now - row["deadline_at"]).total_seconds())
                evidence = {**res.evidence, "late_by_seconds": late_by}

        log.info("action %s/%s → %s (check %s, attempt %d) evidence=%s",
                 row["action_id"], row["action_type"], status, res.status, attempt,
                 res.evidence)

    conn.execute(
        "UPDATE verilays_actions SET status = %s, error = %s, evidence = %s, checker_version = %s, duplicate_of = %s,"
        " attempts = %s, updated_at = %s WHERE action_id = %s",
        (status, error, _jsonb(evidence) if evidence is not None else None, checker_version, duplicate_of, attempt,
         now, row["action_id"]),
    )
    # Marks these values as a check's own, so the chain can tell a later change that no check made.
    if "checked_as" in row:
        conn.execute(f"UPDATE verilays_actions a SET checked_as = {store.VERDICT_MARK} WHERE a.action_id = %s",
                     (row["action_id"],))

    # Only on a change: a verified row is rechecked every pass until its deadline.
    # No run_id: the tool ran outside a trace, so there's nothing to attach the verdict to.
    if status != row["status"] and status in SCORED_STATUSES and row["run_id"]:
        # Platforms get the version with the evidence; the stored evidence stays what the check found.
        sent_evidence = {**(evidence or {}), "checker_version": checker_version}
        for platform in platforms:
            _send_verdict(platform, row, status, sent_evidence)


def _notify(conn, now, url):
    """Send every final failure not sent yet to the webhook, and mark it notified.

    ambiguous and expired are final when set. missing and mismatch are final once the late
    deadline passes, because before that a later check can still make them verified_late.
    Stops at the first failed send: the rest stay unnotified and are tried next pass,
    so a down webhook costs one timeout per pass, not one per failure.
    Returns False when it stopped that way.
    """
    while True:
        with conn.transaction():
            rows = conn.execute(
                "SELECT * FROM verilays_actions"
                " WHERE NOT notified"
                " AND (status IN ('ambiguous', 'expired')"
                " OR (status IN ('missing', 'mismatch')"
                "     AND deadline_at + (deadline_at - created_at) <= %s))"
                " ORDER BY created_at, action_id LIMIT %s FOR UPDATE SKIP LOCKED",
                (now, BATCH_SIZE),
            ).fetchall()
            for row in rows:
                if not _send_to_webhook(url, row, _chain_entry(conn, row["action_id"])):
                    return False
                conn.execute("UPDATE verilays_actions SET notified = true WHERE action_id = %s",
                             (row["action_id"],))
        if len(rows) < BATCH_SIZE:
            return True


def _chain_entry(conn, action_id):
    """The place of the action's newest entry in its chain, as {"seq", "hash"}, for the failure message,
    or None. A failure is sent either way."""
    try:
        with conn.transaction():
            entry = chain.latest_entry(conn, action_id)
    except psycopg.Error as e:
        log.warning("couldn't read the chain: %r", e)
        return None
    return {"seq": entry["seq"], "hash": entry["hash"]} if entry else None


def _webhook_answered(error):
    """Whether a failed send reached the webhook, so the next message is still worth trying."""
    return isinstance(error, urllib.error.HTTPError) or not isinstance(error, OSError)


def _notify_rechecks(conn, url):
    """Announce each change to a sealed verdict once: a re-check, or an edit no check made. A refused one
    is tried next pass; when the webhook can't be reached at all, this stops, so a down webhook costs one
    timeout per pass here."""
    with conn.transaction():
        due = chain.unannounced_rechecks(conn)
    for entry in due:
        try:
            with conn.transaction():
                # Noted before sending and rolled back if that fails. A second worker waits here, then
                # finds it noted.
                noted = conn.execute("INSERT INTO verilays_notices (client, seq) VALUES (%s, %s)"
                                     " ON CONFLICT DO NOTHING", (entry["client"], entry["seq"])).rowcount
                if noted:
                    webhook.send_recheck(url, json.loads(entry["before"]), json.loads(entry["content"]),
                                         entry["hash"])
        except Exception as e:
            log.warning("re-check at entry %s not sent to the webhook, retrying next pass: %r", entry["seq"], e)
            if not _webhook_answered(e):
                return


def _notify_heads(conn, url, now):
    """Send each chain's head: HEAD_AFTER_MOVING after its last one when the chain moved, and
    HEAD_WHEN_QUIET after it when it didn't, so silence means something broke.

    A head is noted only once the webhook took it, so a refused one is tried next pass. A webhook that
    answers with an error for one chain still gets the others; when it can't be reached at all, this
    stops, so a down webhook costs one timeout per pass here.
    """
    with conn.transaction():
        heads = chain.heads(conn)
    for head in heads:
        client = head["client"]
        with conn.transaction():
            conn.execute("INSERT INTO verilays_heads (client) VALUES (%s) ON CONFLICT DO NOTHING", (client,))
            # Locked until the head is sent, so a second worker doesn't send it too.
            last = conn.execute("SELECT * FROM verilays_heads WHERE client = %s FOR UPDATE SKIP LOCKED",
                                (client,)).fetchone()
            if last is None:  # the other worker has it
                continue
            if last["sent_at"] is not None:
                wait = HEAD_AFTER_MOVING if head["hash"] != last["hash"] else HEAD_WHEN_QUIET
                if now - last["sent_at"] < wait:
                    continue
            try:
                final_at = json.loads(head["content"])["final_at"]
                webhook.send_head(url, client or None, head["seq"], head["hash"], final_at)
            except Exception as e:
                log.warning("head of %s not sent to the webhook, retrying next pass: %r",
                            client or "the default chain", e)
                if _webhook_answered(e):
                    continue
                return
            conn.execute("UPDATE verilays_heads SET seq = %s, hash = %s, sent_at = %s WHERE client = %s",
                         (head["seq"], head["hash"], now, client))
            log.info("chain head %s (entry %s) sent to the webhook", head["hash"][:8], head["seq"])


def _notify_trust(conn, url, sending):
    """Send a message for each tool whose trust state is not the saved one, then save it.

    The first pass that ever does this only saves where each tool stands, so upgrading is quiet. A tool
    that appears later was new until then, so it is announced if it is already past that. A change that
    can't be sent stays unsaved and is tried next pass. After one failed send (sending=False) no more
    are tried, so a down webhook costs one timeout per pass.
    """
    save = "INSERT INTO verilays_trust (tool_name, state, reason) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING"
    # shortcut: every tool is judged again each pass, reading up to its `needs` rows; judge only those with
    # new verdicts if that gets slow (a large `needs` over a large store).
    # One transaction, so a second worker waits here until the first notes are all saved.
    with conn.transaction():
        # A row no tool can have (its name is empty) says that watching has begun.
        first_time = conn.execute(save, ("", "", "")).rowcount == 1
        tools = [row["action_type"] for row in
                 conn.execute("SELECT DISTINCT action_type FROM verilays_actions ORDER BY action_type")]
        if first_time:
            for tool in tools:
                record = trust.read(conn, tool)
                conn.execute(save, (tool, record.state, record.reason))
            return
    for tool in tools:
        with conn.transaction():
            conn.execute(save, (tool, trust.NEW, ""))
            # Locked until the message is sent, so a second worker doesn't send it too.
            saved = conn.execute("SELECT state, reason FROM verilays_trust WHERE tool_name = %s"
                                 " FOR UPDATE SKIP LOCKED", (tool,)).fetchone()
            if saved is None:  # the other worker has it
                continue
            record = trust.read(conn, tool)
            if record.state != saved["state"]:
                if not sending:
                    continue
                sending = _send_trust_to_webhook(url, tool, saved, record)
                if not sending:
                    continue
            # The reason is kept fresh too: it is what the next message says the tool was.
            if (record.state, record.reason) != (saved["state"], saved["reason"]):
                conn.execute("UPDATE verilays_trust SET state = %s, reason = %s WHERE tool_name = %s",
                             (record.state, record.reason, tool))


def _send_trust_to_webhook(url, tool, saved, record):
    try:
        webhook.send_trust(url, tool, saved, record)
    except Exception as e:
        log.warning("%s → %s not sent to the webhook, retrying next pass: %r", tool, record.state, e)
        return False
    log.info("%s → %s sent to the webhook", tool, record.state)
    return True


def _send_to_webhook(url, row, chain_entry):
    # A webhook being down must not stop the worker; the row is sent again next pass.
    try:
        webhook.send(url, row, chain_entry)
    except Exception as e:
        log.warning("action %s → %s not sent to the webhook, retrying next pass: %r",
                    row["action_id"], row["status"], e)
        return False
    log.info("action %s → %s sent to the webhook", row["action_id"], row["status"])
    return True


def _export_spans(conn, now, exporter):
    """Send every final verdict in a trace not exported yet as a span, and mark it exported.

    verified_late, ambiguous, expired and failed are final when set. verified is final at its
    deadline, since until then a recheck can make it ambiguous. missing and mismatch are final
    at the late deadline, since until then a recheck can make them verified_late.
    pending and check_error are never final.
    Each batch is one export request and one UPDATE. A failed export leaves the whole batch
    unmarked for the next pass and stops this one, so a down backend costs one timeout per pass.
    """
    while True:
        with conn.transaction():
            rows = conn.execute(
                "SELECT * FROM verilays_actions"
                " WHERE NOT otel_exported AND run_id IS NOT NULL"
                " AND (status IN ('verified_late', 'ambiguous', 'expired', 'failed')"
                " OR (status = 'verified' AND deadline_at <= %s)"
                " OR (status IN ('missing', 'mismatch')"
                "     AND deadline_at + (deadline_at - created_at) <= %s))"
                " ORDER BY created_at, action_id LIMIT %s FOR UPDATE SKIP LOCKED",
                (now, now, BATCH_SIZE),
            ).fetchall()
            if not rows:
                return
            if not _send_spans(exporter, rows):
                return
            action_ids = [row["action_id"] for row in rows]
            conn.execute("UPDATE verilays_actions SET otel_exported = true WHERE action_id = ANY(%s)",
                         (action_ids,))
        if len(rows) < BATCH_SIZE:
            return


def _send_spans(exporter, rows):
    # Sent synchronously so rows are marked only once the backend took them; the next pass retries otherwise.
    from opentelemetry.sdk.trace.export import SpanExportResult

    try:
        spans = [otel.verdict_span(row) for row in rows]
        result = exporter.export(spans)
    except Exception as e:
        log.warning("%d verdict(s) not exported as spans, retrying next pass: %r", len(rows), e)
        return False
    if result != SpanExportResult.SUCCESS:
        log.warning("%d verdict(s) not exported as spans (%s), retrying next pass", len(rows), result.name)
        return False
    log.info("%d verdict(s) exported as spans", len(rows))
    return True


def _next_status(old_status, checked_status, past_deadline):
    status = "pending"

    if old_status == "verified" and checked_status != "verified":
        status = "ambiguous"
    elif checked_status == "verified":
        # The write is there with the right values; after the deadline it is late, not lost.
        # A verified row is only rechecked before its deadline, so it never lands here late.
        status = "verified_late" if past_deadline else "verified"
    elif checked_status == "mismatch":
        status = "mismatch"
    elif checked_status == "not_found" and past_deadline:
        # missing for now; the row is checked again until its late deadline.
        status = "missing"

    return status


def _find_earlier_duplicate(conn, row):
    """The id of an earlier, not failed, call of the same tool for the same client with the same
    fields_to_compare values within its duplicate_window, or None. Only row checks (action.postgres,
    action.mysql) have fields_to_compare.
    """
    if row["system"] not in _ROW_CHECKS or not row["check"]:
        return None
    check = _ROW_CHECKS[row["system"]].from_saved(row["check"])
    if not check.fields_to_compare:
        return None
    # shortcut: every field in fields_to_compare counts, so a different `notes` hides a duplicate;
    # add a separate list of identity fields if that bites.
    same_values = {argument: row["params"][argument] for argument in check.fields_to_compare.values()}
    window = verilays.parse_duration(check.duplicate_window)
    # Never another client's call: its id would be sealed with this verdict. A store without the column
    # has no clients.
    same_client, client = (" AND client IS NOT DISTINCT FROM %s", (row["client"],)) if "client" in row else ("", ())
    earlier = conn.execute(
        "SELECT action_id FROM verilays_actions"
        " WHERE action_type = %s AND params @> %s AND status <> 'failed'"
        f" AND (created_at, action_id) < (%s, %s) AND created_at >= %s{same_client}"
        " ORDER BY created_at, action_id LIMIT 1",
        (row["action_type"], _jsonb(same_values), row["created_at"], row["action_id"],
         row["created_at"] - window, *client),
    ).fetchone()
    return earlier["action_id"] if earlier else None


def retry_check_errors():
    """Move check_error rows back to pending. Called when the worker starts: its config may be fixed now."""
    with psycopg.connect(verilays._dsn) as conn:
        count = conn.execute(
            "UPDATE verilays_actions SET status = 'pending', error = NULL, updated_at = now()"
            " WHERE status = 'check_error'"
        ).rowcount
    if count:
        log.info("%d check_error action(s) back to pending for a new try", count)


def run_every(seconds, stop):
    """Run a check pass every `seconds` until `stop` (a threading.Event) is set.

    A failed pass (e.g. the store is down) is logged and tried again next time.
    """
    while not stop.is_set():
        try:
            run_once()
        except Exception:
            log.warning("check pass failed, retrying in %ss", seconds, exc_info=True)
        stop.wait(seconds)

