"""Opt-in (`verilays backfill --write-to-retell`): each Retell call's look-back verdict written onto the call.

The note is one `verilays` entry in the call's metadata, beside the team's own keys:

    {"verilays": {"status": "missing", "reason": "create_booking tc_04a: not found",
                  "checked_at": "2026-12-09T12:00:00Z"}}

- Merged, never replaced: the call is read fresh, and its whole metadata is sent back with only the
  `verilays` entry added or replaced (Retell's docs don't say whether an update merges, so we never rely on it).
- Changes only: a call whose note already has this status and reason isn't written again.
- Failure is local: a failed write is counted and said, and the look-back carries on. A key that can't edit
  calls is said once, and nothing more is tried.
"""
import os
import urllib.parse
from dataclasses import dataclass, field

from .pull import _Http, _HttpError
from .report_text import _attention_lines, _diff_text

ENTRY = "verilays"
MAX_REASON = 300
# Which of a call's tool calls its note is about: the first that needs attention, else the least sure.
_RANK = {"attention": 0, "ambiguous": 1, "verified": 2}


@dataclass
class WriteBack:
    """What the write-back did: counts, and the lines to show (failures, a refused key)."""
    written: int = 0
    unchanged: int = 0
    failed: int = 0
    refused: bool = False
    messages: list = field(default_factory=list)

    def summary(self):
        if self.refused and not self.written:
            return "Retell: no verdicts written back."
        parts = [f"wrote the verdict onto {self.written} {'call' if self.written == 1 else 'calls'}"]
        if self.unchanged:
            parts.append(f"{self.unchanged} unchanged since the last run")
        if self.failed:
            parts.append(f"{self.failed} failed")
        return "Retell: " + ", ".join(parts) + "."


def _headline(verdict):
    """(rank, status, reason) for one tool call's verdict; None when it isn't a verdict yet (unchecked)."""
    action = verdict.action
    who = f"{action.tool} {action.call_id}"
    lines = list(_attention_lines(verdict))
    if lines:
        _, label, *parts = lines[0]
        status = "duplicate" if label == "duplicate" else verdict.status
        text = label if status == "mismatch" and label != "mismatch" else ""
        detail = "; ".join(part for part in (text, *parts) if part)
        return _RANK["attention"], status, f"{who}: {detail or status}"
    if verdict.status == "ambiguous":
        detail = "; ".join(part for part in (verdict.reason, _diff_text(verdict)) if part)
        return _RANK["ambiguous"], "ambiguous", f"{who}: {detail or 'ambiguous'}"
    if verdict.status == "verified":
        return _RANK["verified"], "verified", None
    return None


def call_notes(verdicts, checked_at):
    """{Retell call id: the `verilays` entry} for the calls that have at least one verdict.

    Tool calls with no check in the setup, calls that couldn't be fetched, and verdicts that are only
    "unchecked" (the record may still be settling) say nothing about the call, so they're left out.
    """
    by_call = {}
    for verdict in verdicts:
        action = verdict.action
        if verdict.no_setup or action.fetch_error or not action.trace_id:
            continue
        headline = _headline(verdict)
        if headline is not None:
            by_call.setdefault(action.trace_id, []).append(headline)
    at = checked_at.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    notes = {}
    for call_id, headlines in by_call.items():
        headlines.sort(key=lambda h: h[0])
        rank, status, reason = headlines[0]
        if status == "verified":
            reason = f"{len(headlines)} tool {'call' if len(headlines) == 1 else 'calls'} checked, all verified"
        else:
            more = sum(1 for h in headlines[1:] if h[0] == _RANK["attention"])
            if more:
                reason += f" (and {more} more to look at)"
        if len(reason) > MAX_REASON:
            reason = reason[:MAX_REASON - 1] + "…"
        notes[call_id] = {"status": status, "reason": reason, "checked_at": at}
    return notes


def _refused(e):
    return e.status in (401, 403)


def write_to_retell(notes, limiter):
    """Write each call's note onto it. Never raises for Retell's answers: the result says what happened."""
    done = WriteBack()
    if not notes:
        return done
    key = os.environ.get("RETELL_API_KEY")
    if not key:
        done.refused = True
        done.messages.append("RETELL_API_KEY isn't set, so the verdicts weren't written back to Retell.")
        return done
    base = os.environ.get("RETELL_BASE_URL", "https://api.retellai.com").rstrip("/")
    http = _Http(limiter, {"Authorization": f"Bearer {key}"})
    for call_id, entry in sorted(notes.items()):
        quoted = urllib.parse.quote(str(call_id), safe="")
        try:
            call = http.get(f"{base}/v2/get-call/{quoted}")
            if not isinstance(call, dict):
                # Without the call's current metadata, a write could wipe the team's own keys.
                done.failed += 1
                done.messages.append(f"Call {call_id}: Retell's answer wasn't a call, so nothing was written.")
                continue
            metadata = call.get("metadata")
            if metadata is None:
                metadata = {}
            if not isinstance(metadata, dict):
                done.failed += 1
                done.messages.append(f"Call {call_id}: its metadata isn't an object, so it was left alone.")
                continue
            old = metadata.get(ENTRY)
            if isinstance(old, dict) and (old.get("status"), old.get("reason")) == (entry["status"], entry["reason"]):
                done.unchanged += 1
                continue
            http.patch(f"{base}/v2/update-call/{quoted}", {"metadata": {**metadata, ENTRY: entry}})
            done.written += 1
        except _HttpError as e:
            if _refused(e):
                done.refused = True
                done.messages.append(
                    "Your Retell key can't edit calls, so the verdicts weren't written back "
                    f"({e}). The report and the store are unaffected.")
                break
            done.failed += 1
            done.messages.append(f"Couldn't write the verdict onto call {call_id}: {e}")
    return done
