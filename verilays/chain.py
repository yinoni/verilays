"""Seals every final verdict into a chain, where each entry's hash covers the entry before it.

A verdict that is changed, removed or moved after it was sealed no longer adds up, and anyone with a
proof file can check that with verify(), which needs no database, network or settings.

The way an entry is hashed (see digest) is a public contract: proofs handed out earlier must keep
verifying. A change to it needs a new FORMAT, and verify() still accepting the old one.
"""
import datetime
import hashlib
import json
import re

import psycopg
from psycopg.rows import dict_row

from verilays.platforms import describe
from verilays.store import FINAL_BY

FORMAT = 1

# The previous hash of a chain's first entry.
START = "0" * 64

BATCH_SIZE = 100

# When the verdict became final, written like FINAL for the action table aliased as a.
FINAL_AT = ("CASE WHEN a.status = 'verified' THEN a.deadline_at"
            " WHEN a.status IN ('missing', 'mismatch') THEN a.deadline_at + (a.deadline_at - a.created_at)"
            " ELSE a.updated_at END")


class ProofError(Exception):
    """Why a proof can't be made, or why one doesn't check out, in words for the person reading."""


def digest(content):
    """The entry's hash: SHA-256 of its content as JSON with sorted keys, no spaces, in UTF-8."""
    text = _canonical(content)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical(content):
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


def _verdict(row, seq, previous):
    """What the hash covers for the action's verdict."""
    duplicate_of = row["duplicate_of"]
    return {
        "kind": "verdict",
        "client": None,
        "seq": seq,
        "action_id": str(row["action_id"]),
        "tool": row["action_type"],
        "system": row["system"],
        "status": row["status"],
        "evidence": row["evidence"],
        "checker_version": row["checker_version"],
        "duplicate_of": str(duplicate_of) if duplicate_of else None,
        "final_at": _final_at(row),
        "replaces": None,
        "prev_hash": previous,
    }


def seal(conn, now):
    """Append every verdict that is final by `now` and not in the chain yet, oldest first,
    in batches of BATCH_SIZE, one transaction per batch. conn returns dict rows."""
    while True:
        with conn.transaction():
            last = conn.execute(
                "SELECT seq, hash FROM verilays_chain WHERE client = '' ORDER BY seq DESC LIMIT 1").fetchone()
            seq, previous = (last["seq"], last["hash"]) if last else (0, START)
            # shortcut: each pass looks for unsealed verdicts among all the final ones; mark sealed
            # rows on the action table if that gets slow.
            rows = conn.execute(
                f"SELECT a.* FROM verilays_actions a WHERE {FINAL_BY.format(now='%(now)s')}"
                " AND NOT EXISTS (SELECT 1 FROM verilays_chain c"
                "                 WHERE c.action_id = a.action_id AND c.kind = 'verdict')"
                f" ORDER BY {FINAL_AT}, a.action_id LIMIT %(limit)s",
                {"now": now, "limit": BATCH_SIZE},
            ).fetchall()
            for row in rows:
                seq += 1
                content = _verdict(row, seq, previous)
                entry_hash = digest(content)
                conn.execute(
                    "INSERT INTO verilays_chain (seq, kind, action_id, content, prev_hash, hash)"
                    " VALUES (%s, 'verdict', %s, %s, %s, %s)",
                    (seq, row["action_id"], _canonical(content), previous, entry_hash),
                )
                previous = entry_hash
        if len(rows) < BATCH_SIZE:
            return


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
            "SELECT seq, content, hash FROM verilays_chain WHERE client = %s AND seq >= %s ORDER BY seq",
            (first["client"], first["seq"])).fetchall()

    parsed = []
    for entry in entries:
        try:
            content = json.loads(entry["content"])
        except ValueError:
            raise ProofError(f"entry {entry['seq']} in the store can't be read: it was changed after it was sealed")
        parsed.append({"content": content, "hash": entry["hash"]})
    # With the entry before it gone (or no entry before it), the entry's own link is all there is.
    previous = before["hash"] if before else parsed[0]["content"].get("prev_hash")
    return {"format": FORMAT, "action_id": str(action_id), "client": first["client"] or None,
            "previous_hash": previous, "entries": parsed}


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
    entries = proof["entries"]
    if not entries:
        raise ProofError("this proof has no entries")

    previous, expected = proof["previous_hash"], None
    for entry in entries:
        content = entry["content"]
        seq = content["seq"]
        if content["client"] != proof["client"]:
            raise ProofError(f"entry {seq} belongs to another client")
        if expected is not None and seq != expected:
            raise ProofError(f"entry {expected} is missing or out of order (found entry {seq} in its place)")
        if digest(content) != entry["hash"]:
            raise ProofError(f"entry {seq} was changed after it was sealed")
        if content["prev_hash"] != previous:
            raise ProofError(f"entry {seq} doesn't follow the one before it: the chain is broken there")
        previous, expected = entry["hash"], seq + 1

    of_action = [entry["content"] for entry in entries if entry["content"]["action_id"] == proof["action_id"]]
    if not of_action or entries[0]["content"]["action_id"] != proof["action_id"]:
        raise ProofError(f"this proof doesn't start with an entry for action {proof['action_id']}")

    covered = _covering(proof, head) if head else None
    return _report(entries, of_action, covered)


def _covering(proof, head):
    """The entry whose hash is `head`. Every entry in a proof is at or after the action's first one."""
    head = head.strip().lower()
    if not re.fullmatch("[0-9a-f]{64}", head):
        raise ProofError("give the head as its full fingerprint: 64 letters and digits")
    for entry in proof["entries"]:
        if entry["hash"] == head:
            return entry
    if head == proof["previous_hash"]:
        raise ProofError("the head you gave is from before this verdict was sealed, so it doesn't cover it")
    raise ProofError("the head you gave isn't in this proof: the chain was rebuilt, or the head is another chain's")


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
    evidence = _clean(evidence)
    try:
        # Sealed evidence has its names sorted; what was looked up reads best first.
        return describe(status, dict(sorted((evidence or {}).items(), key=lambda item: item[0] != "key"))).split("\n")
    except Exception:  # a custom check's evidence in a shape describe() doesn't know
        return [describe(_shown(status), None), _canonical(evidence)]


def _when(timestamp):
    return f"{datetime.datetime.fromisoformat(timestamp).astimezone(datetime.timezone.utc):%d %b %Y %H:%M} UTC"


def _report(entries, of_action, covered):
    first, last = entries[0]["content"]["seq"], entries[-1]["content"]["seq"]
    count = "1 entry" if len(entries) == 1 else f"{len(entries)} entries, {first} to {last}"
    lines = [f"Intact: {count}, nothing changed, missing or out of order.", ""]
    for content in of_action:
        client = _shown(content["client"]) if content["client"] else "none (the default chain)"
        sentence, *details = _verdict_lines(content["status"], content["evidence"])
        lines += [f"Action {_shown(content['action_id'])}",
                  f"  tool     {_shown(content['tool'])} ({_shown(content['system'])})",
                  f"  client   {client}",
                  f"  verdict  {sentence}"]
        lines += [f"           {detail}" for detail in details]
        if content["duplicate_of"]:
            lines.append(f"           A duplicate of action {_shown(content['duplicate_of'])}")
        lines.append(f"  final    {_when(content['final_at'])}")
        if content["checker_version"]:
            lines.append(f"  checked  by verilays {_shown(content['checker_version'])}")
        lines.append("")
    lines.append(f"Head: {entries[-1]['hash']}")
    if covered:
        lines.append(f"This verdict is sealed under the head you gave (entry {covered['content']['seq']},"
                     f" a verdict final {_when(covered['content']['final_at'])}).")
    else:
        lines.append("This shows the file agrees with itself. To rule out a chain that was rebuilt, run it again"
                     " with --head and a fingerprint you received earlier.")
    return "\n".join(lines)
