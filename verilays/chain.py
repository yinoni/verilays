"""Seals every final verdict into a chain, where each entry's hash covers the entry before it.

A verdict that is changed, removed or moved after it was sealed no longer adds up, and anyone with a
proof file can check that with verify(), which needs no database, network or settings.

A sealed verdict is never rewritten. When the action's row says something else afterwards, an entry is
added that names the one it replaces: "recheck" when a check wrote the new values, "changed" when the row
was changed by anything else.

Each client (see verilays.client) has a chain of its own, numbered from 1, so a proof for one client
holds nothing about another. Actions with no client share the default chain.

An entry's content is a JSON text, and its hash is the SHA-256 of exactly that text. The proof file
carries the text as it is, so checking a hash never depends on writing the JSON the same way again.
This, and the fields in the content, are a public contract: proofs handed out earlier must keep
verifying. A change needs a new FORMAT, and verify() still accepting the old one.
"""
import datetime
import hashlib
import json
import re

import psycopg
from psycopg.rows import dict_row

from verilays.platforms import describe
from verilays.store import FINAL_BY, VERDICT_MARK

FORMAT = 1

# An action has one "verdict" entry. A "recheck" is a later check that came to something else; "changed"
# is a later change to its row that no check made.
KINDS = ("verdict", "recheck", "changed")

# The previous hash of a chain's first entry.
START = "0" * 64

BATCH_SIZE = 100

# What a re-check compares: the fields of a verdict that a later check could come to differently.
COMPARED = ("tool", "system", "status", "evidence", "checker_version", "duplicate_of")

# When the verdict became final, written like FINAL for the action table aliased as a.
FINAL_AT = ("CASE WHEN a.status = 'verified' THEN a.deadline_at"
            " WHEN a.status IN ('missing', 'mismatch') THEN a.deadline_at + (a.deadline_at - a.created_at)"
            " ELSE a.updated_at END")


class ProofError(Exception):
    """Why a proof can't be made, or why one doesn't check out, in words for the person reading."""


def digest(content):
    """The entry's hash: SHA-256 of its content text, in UTF-8."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _as_text(content):
    """The content as the JSON text that gets stored and hashed: sorted keys, no spaces."""
    return json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _final_at(row):
    """FINAL_AT worked out from a row, in UTC, so every worker writes the same string."""
    utc = datetime.timezone.utc
    created, deadline = row["created_at"].astimezone(utc), row["deadline_at"].astimezone(utc)
    if row["status"] == "verified":
        final = deadline
    elif row["status"] in ("missing", "mismatch"):
        final = deadline + (deadline - created)
    else:
        final = row["updated_at"].astimezone(utc)
    return final.isoformat()


def _sealed_evidence(row):
    """The part of the row's evidence that goes into the chain, and so into proofs.

    Never a value a check read from the checked system: when a tool names the wrong record, that value is
    someone else's. The names of the fields that differed are kept, and for the built-in checks, what was
    looked up, which is the tool's own value.
    """
    evidence = row["evidence"]
    if not isinstance(evidence, dict):
        return None
    sealed = {}
    if row.get("check"):  # a built-in check, so these names mean what the built-in checks put there
        sealed = {name: evidence[name] for name in ("key", "rows", "events") if name in evidence}
    if isinstance(evidence.get("diff"), dict):
        sealed["differed"] = sorted(evidence["diff"])
    for name in ("still_exists", "changed_after_verify"):
        if evidence.get(name) is True:
            sealed[name] = True
    if type(evidence.get("late_by_seconds")) is int:
        sealed["late_by_seconds"] = evidence["late_by_seconds"]
    return sealed


def _content(row, client, seq, previous, duplicate_of, replaces=None):
    """What the hash covers: the action's verdict, or with replaces, what its row came to say later."""
    checked = row.get("checked_as") == row["verdict_mark"]
    return {
        "kind": "verdict" if replaces is None else "recheck" if checked else "changed",
        "client": client or None,
        "seq": seq,
        "action_id": str(row["action_id"]),
        "tool": row["action_type"],
        "system": row["system"],
        "status": row["status"],
        "evidence": _sealed_evidence(row),
        "checker_version": row["checker_version"],
        "duplicate_of": str(duplicate_of) if duplicate_of else None,
        # A later entry's verdict is the one its row last got.
        "final_at": _final_at(row) if replaces is None else
                    row["updated_at"].astimezone(datetime.timezone.utc).isoformat(),
        "replaces": replaces,
        "prev_hash": previous,
    }


def seal(conn, now):
    """Append what is final by `now` and not in its chain yet, oldest first, in batches of BATCH_SIZE,
    one transaction per batch: each new verdict, and each sealed verdict that has changed since.
    conn returns dict rows."""
    # Not sealed, or updated since its newest entry was written.
    due = (f"{FINAL_BY.format(now='%(now)s')} AND NOT EXISTS (SELECT 1 FROM verilays_chain c"
           " WHERE c.action_id = a.action_id AND c.written_at >= a.updated_at)")
    order = f"ORDER BY {FINAL_AT}, a.action_id"
    # Found once, then sealed a batch at a time: looking again for each batch would make the first
    # pass over a long history quadratic.
    # shortcut: each pass looks for unsealed verdicts among all the final ones; mark sealed rows on
    # the action table if that gets slow. A row updated without a new verdict is also compared again on
    # every pass, so a bulk update of a large store slows each one until then.
    with conn.transaction():
        ids = [row["action_id"] for row in conn.execute(
            f"SELECT a.action_id FROM verilays_actions a WHERE {due} {order}", {"now": now})]
    for start in range(0, len(ids), BATCH_SIZE):
        with conn.transaction():
            # A row another worker is checking is locked: skipped, and sealed on a later pass.
            rows = conn.execute(
                f"SELECT a.*, {VERDICT_MARK} AS verdict_mark FROM verilays_actions a"
                f" WHERE a.action_id = ANY(%(ids)s) AND {due} {order}"
                " FOR UPDATE OF a SKIP LOCKED",
                {"ids": ids[start:start + BATCH_SIZE], "now": now},
            ).fetchall()
            # A sealed action stays in the chain it is in, whatever its row says its client is now.
            sealed_in = {entry["action_id"]: entry["client"] for entry in conn.execute(
                "SELECT action_id, client FROM verilays_chain WHERE action_id = ANY(%s) AND kind = 'verdict'",
                ([row["action_id"] for row in rows],))}
            by_client = {}
            for row in rows:
                # A store without the client column has one chain.
                client = sealed_in.get(row["action_id"], row.get("client") or "")
                by_client.setdefault(client, []).append(row)
            # In name order, so two workers can't each wait for a chain the other one holds.
            for client, theirs in sorted(by_client.items()):
                _append(conn, client, theirs)


def _append(conn, client, rows):
    """Add these rows' verdicts and later changes to the client's chain, inside the caller's transaction."""
    # Held until the transaction ends: a second worker reads the chain's end only after these are in it.
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"verilays_chain:{client}",))
    last = conn.execute(
        "SELECT seq, hash FROM verilays_chain WHERE client = %s ORDER BY seq DESC LIMIT 1", (client,)).fetchone()
    seq, previous = (last["seq"], last["hash"]) if last else (0, START)
    for row in rows:
        # Read under the lock, so a second worker's entry for this action is seen.
        sealed = latest_entry(conn, row["action_id"])
        if sealed and (sealed["client"] != client or row["updated_at"] <= sealed["written_at"]):
            continue
        content = _content(row, client, seq + 1, previous, _own_duplicate_of(conn, row, client),
                           replaces=sealed["seq"] if sealed else None)
        text = _as_text(content)
        if sealed:
            before, after = json.loads(sealed["content"]), json.loads(text)
            if all(before[field] == after[field] for field in COMPARED):
                continue
        seq, entry_hash = seq + 1, digest(text)
        conn.execute(
            "INSERT INTO verilays_chain (client, seq, kind, action_id, replaces, content, prev_hash, hash)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (client, seq, content["kind"], row["action_id"], content["replaces"], text, previous, entry_hash),
        )
        previous = entry_hash


def latest_entry(conn, action_id):
    """The action's newest entry, or None when it isn't sealed."""
    return conn.execute("SELECT client, seq, hash, content, written_at FROM verilays_chain WHERE action_id = %s"
                        " ORDER BY seq DESC LIMIT 1", (action_id,)).fetchone()


def first_seen(conn, action_id):
    """The content of the action's first entry that had found its record right, or None."""
    for entry in conn.execute("SELECT content FROM verilays_chain WHERE action_id = %s ORDER BY seq", (action_id,)):
        content = json.loads(entry["content"])
        # ambiguous: it was found on time, then changed. An edit no check made saw nothing.
        if content["kind"] != "changed" and content["status"] in ("verified", "verified_late", "ambiguous"):
            return content
    return None


def unannounced_rechecks(conn):
    """The entries that replaced one and the webhook hasn't taken yet, each with the content it replaced
    as `before`."""
    return conn.execute(
        "SELECT c.client, c.seq, c.hash, c.content, old.content AS before FROM verilays_chain c"
        " JOIN verilays_chain old ON old.client = c.client AND old.seq = c.replaces"
        " WHERE c.replaces IS NOT NULL AND NOT EXISTS (SELECT 1 FROM verilays_notices n"
        " WHERE n.client = c.client AND n.seq = c.seq) ORDER BY c.written_at, c.client, c.seq").fetchall()


def _own_duplicate_of(conn, row, client):
    """The row's duplicate_of, unless it is another client's action: a worker from before clients matched
    duplicates across them, and that id doesn't belong in this client's chain."""
    duplicate_of = row["duplicate_of"]
    if duplicate_of is None or "client" not in row:
        return duplicate_of
    anothers = conn.execute(
        "SELECT 1 FROM verilays_actions WHERE action_id = %s AND client IS DISTINCT FROM %s",
        (duplicate_of, client or None)).fetchone()
    return None if anothers else duplicate_of


def default_chain_warning(dsn, proof):
    """What to tell whoever made a default-chain proof in a store that has clients, or None."""
    if proof["client"] is not None:
        return None
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        if conn.execute("SELECT 1 FROM verilays_chain WHERE client <> '' LIMIT 1").fetchone() is None:
            return None
    return ("Note: this proof is from the default chain, so it holds every later verdict that has no client."
            " Hand it only to someone who may see all of those.")


def sealed_among(conn, action_ids):
    """Which of these actions already have an entry in the chain."""
    return {row["action_id"] for row in conn.execute(
        "SELECT action_id FROM verilays_chain WHERE action_id = ANY(%s)", (action_ids,))}


def heads(conn):
    """Each chain's newest entry, as rows of client ('' for the default chain), seq, hash and content."""
    # Steps from one chain to the next along the primary key, so a long history costs no more than a short
    # one: DISTINCT ON would read and sort every entry on every worker pass.
    newest = "SELECT client, seq FROM verilays_chain {where} ORDER BY client DESC, seq DESC LIMIT 1"
    return conn.execute(
        f"WITH RECURSIVE head AS (({newest.format(where='')}) UNION ALL SELECT next.client, next.seq FROM head,"
        f" LATERAL ({newest.format(where='WHERE client < head.client')}) AS next)"
        " SELECT client, seq, c.hash, c.content FROM head JOIN verilays_chain c USING (client, seq)"
        " ORDER BY client").fetchall()


def _find_action(conn, given, sealed):
    """The action whose id is `given`, or starts with it, as `verilays report` shows ids."""
    start = given.strip().lower()
    if not re.fullmatch("[0-9a-f][0-9a-f-]{7,35}", start):
        raise ProofError(f"{given} isn't an action id: give the id, or at least its first 8 characters")
    tables = ["verilays_actions", "verilays_chain"] if sealed else ["verilays_actions"]
    found = conn.execute(
        " UNION ".join(f"SELECT action_id FROM {table} WHERE action_id::text LIKE %(start)s" for table in tables)
        + " LIMIT 2", {"start": start + "%"}).fetchall()
    if not found:
        raise ProofError(f"no action {start} in this store")
    if len(found) > 1:
        raise ProofError(f"more than one action id starts with {start}: give more of it")
    return found[0]["action_id"]


def build_proof(dsn, given):
    """The proof for one action: its chain from the action's first entry to the head."""
    with psycopg.connect(dsn, connect_timeout=5, row_factory=dict_row) as conn:
        sealed = conn.execute("SELECT to_regclass('verilays_chain') IS NOT NULL AS there").fetchone()["there"]
        action_id = _find_action(conn, given, sealed)
        first = sealed and conn.execute(
            "SELECT client, seq FROM verilays_chain WHERE action_id = %s ORDER BY seq LIMIT 1",
            (action_id,)).fetchone()
        if not first:
            action = conn.execute("SELECT status FROM verilays_actions WHERE action_id = %s", (action_id,)).fetchone()
            raise ProofError(f"action {action_id} isn't sealed yet (its status is {action['status']}):"
                             " the worker seals a verdict on its first pass after it becomes final")
        before = conn.execute("SELECT hash FROM verilays_chain WHERE client = %s AND seq = %s",
                              (first["client"], first["seq"] - 1)).fetchone()
        entries = conn.execute(
            "SELECT content, prev_hash, hash FROM verilays_chain WHERE client = %s AND seq >= %s ORDER BY seq",
            (first["client"], first["seq"])).fetchall()

    # With the entry before it gone (or no entry before it), the entry's own link is all there is.
    previous = before["hash"] if before else entries[0]["prev_hash"]
    return {"format": FORMAT, "action_id": str(action_id), "client": first["client"] or None,
            "previous_hash": previous,
            "entries": [{"content": entry["content"], "hash": entry["hash"]} for entry in entries]}


def verify(proof, head=None):
    """Check a proof, and that `head` (a fingerprint received earlier) covers its action.

    Returns the report to print. Raises ProofError naming the first entry that doesn't add up.
    """
    try:
        return _verify(proof, head)
    except ProofError:
        raise
    except Exception as e:
        raise ProofError(f"this isn't a proof file verilays can read ({type(e).__name__})")


def _verify(proof, head):
    if proof["format"] != FORMAT:
        raise ProofError(f"this proof has format {proof['format']!r} and this verilays reads format {FORMAT}:"
                         " upgrade verilays and run it again")
    if not proof["entries"]:
        raise ProofError("this proof has no entries")

    contents, previous, expected, has_verdict = [], proof["previous_hash"], None, set()
    for entry in proof["entries"]:
        name = "the first entry" if expected is None else f"entry {expected}"
        try:
            content = json.loads(entry["content"])
            seq = content["seq"]
        except (ValueError, KeyError, TypeError):
            raise ProofError(f"{name} was changed after it was sealed: it can't be read")
        if type(seq) is not int:
            raise ProofError(f"{name} was changed after it was sealed: its number isn't a number")
        if content["client"] != proof["client"]:
            raise ProofError(f"entry {seq} belongs to another client")
        if expected is not None and seq != expected:
            raise ProofError(f"entry {expected} is missing or out of order (found entry {seq} in its place)")
        if digest(entry["content"]) != entry["hash"]:
            raise ProofError(f"entry {seq} was changed after it was sealed")
        if content["prev_hash"] != previous:
            raise ProofError(f"entry {seq} doesn't follow the one before it: the chain is broken there")
        if content["kind"] not in KINDS:
            raise ProofError(f"entry {seq} is of a kind this verilays doesn't know")
        if content["kind"] == "verdict":
            if content["action_id"] in has_verdict:
                raise ProofError(f"entry {seq} is a second verdict for one action, which an honest chain never has")
            has_verdict.add(content["action_id"])
        contents.append(content)
        previous, expected = entry["hash"], seq + 1

    first = contents[0]
    if first["action_id"] != proof["action_id"] or first["kind"] != "verdict":
        raise ProofError(f"this proof doesn't start with the verdict of action {_shown(proof['action_id'])}")

    covering = _covering(proof, head) if head else None
    return _report(proof, contents, covering)


def _covering(proof, head):
    """Where in the proof the entry with hash `head` is. Every entry is at or after the action's first one."""
    head = head.strip().lower()
    if not re.fullmatch("[0-9a-f]{64}", head):
        raise ProofError("give the head as its full fingerprint: 64 letters and digits")
    for index, entry in enumerate(proof["entries"]):
        if entry["hash"] == head:
            return index
    if head == proof["previous_hash"]:
        raise ProofError("the head you gave is from before this verdict was sealed, so it doesn't cover it")
    raise ProofError("the head you gave isn't in this proof: the file was cut short, the chain was rebuilt,"
                     " or the head is another chain's")


def _shown(value):
    """A value from the file, safe to print: a line break or a terminal code in it can't fake a line."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in str(value))


def _clean(value):
    if isinstance(value, str):
        return _shown(value)
    if isinstance(value, dict):
        return {_shown(name): _clean(item) for name, item in value.items()}
    if isinstance(value, list):
        return [_clean(item) for item in value]
    return value


def _verdict_lines(status, evidence):
    """The status's sentence, then the evidence, as the webhook and the traces word it."""
    status, evidence = _shown(status), _clean(evidence)
    try:
        # Sealed evidence has its names sorted; what was looked up reads best first.
        return describe(status, dict(sorted((evidence or {}).items(), key=lambda item: item[0] != "key"))).split("\n")
    except Exception:  # a custom check's evidence in a shape describe() doesn't know
        return [describe(status, None), _as_text(evidence)]


def _when(timestamp):
    return f"{datetime.datetime.fromisoformat(timestamp).astimezone(datetime.timezone.utc):%d %b %Y %H:%M} UTC"


def _report(proof, contents, covering):
    count = "1 entry" if len(contents) == 1 else (
        f"{len(contents)} entries, {contents[0]['seq']} to {contents[-1]['seq']}")
    lines = [f"Intact: {count}, none changed, removed from between them or moved.", ""]
    for index, content in enumerate(contents):
        if content["action_id"] != proof["action_id"]:
            continue
        client = _shown(content["client"]) if content["client"] else "none (the default chain)"
        sentence, *details = _verdict_lines(content["status"], content["evidence"])
        heading = {"verdict": f"Action {_shown(content['action_id'])}",
                   "recheck": f"Checked again (entry {content['seq']})",
                   "changed": f"Changed without a new check (entry {content['seq']})"}[content["kind"]]
        lines += [heading,
                  f"  tool     {_shown(content['tool'])} ({_shown(content['system'])})",
                  f"  client   {client}",
                  f"  verdict  {sentence}"]
        lines += [f"           {detail}" for detail in details]
        if content["duplicate_of"]:
            lines.append(f"           A duplicate of action {_shown(content['duplicate_of'])}")
        lines.append(f"  final    {_when(content['final_at'])}")
        if content["checker_version"] and content["kind"] != "changed":
            lines.append(f"  checked  by verilays {_shown(content['checker_version'])}")
        if covering is not None and index > covering:
            lines.append("  NOTE     added after the head you gave, so that head doesn't vouch for this part")
        lines.append("")
    lines.append(f"Head: {proof['entries'][-1]['hash']}")
    if covering is None:
        lines.append(f"This shows the file agrees with itself, not that it is complete: entries after entry"
                     f" {contents[-1]['seq']} could have been left off, or the chain rebuilt. To rule that out, run"
                     " it again with --head and the newest fingerprint you received.")
    else:
        covered = contents[covering]
        lines.append(f"This verdict is sealed under the head you gave (entry {covered['seq']},"
                     f" a verdict final {_when(covered['final_at'])}).")
        lines.append(f"Nothing up to entry {covered['seq']} was left off; only a newer fingerprint can show that"
                     " for later entries.")
    return "\n".join(lines)
